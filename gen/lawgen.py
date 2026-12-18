#!/usr/bin/env python3
"""lawgen (campfire edition) — generate executable laws from a Rails app's declarations.

    lawgen.py APP.ir.json OUTDIR

APP.ir.json is what `export/` (rh-export) prints: Roundhouse's ingested App
plus the flattened route table. OUTDIR receives:

    App.lean      State (one Lean structure per table, raw cells), helper
                  predicates for the conventions found, and the laws
    mapping.json  how to read a State from the app's SQLite database
    routes.json   the live routes (action defined or template present),
                  with the filters that apply to each, for the driver's
                  coverage report
    laws.md       every generated law and the declaration it came from
    skipped.md    declarations seen but not turned into laws, and why

Derived from lawgen/gen/lawgen.py (the blog experiment). What changed and
why is in README.md ("What was taken from lawgen"). In short: the blog
generator derived both the laws *and* the driver from the IR; a Campfire
request cannot be built from a route and a strong-params list (rich text,
user_ids[], tokens mailed out, bot keys), so the driver is hand-written
here and the generator only emits laws, State and mapping. The law
families are keyed on declaration kinds as before, with new ones for what
Campfire declares and the blog did not: filter chains with only/except/skip
and redeclaration, `ensure_can_administer`, lookups through
`Current.user.<association>`, enums, `touch: true`, STI subclasses,
`has_rich_text`, `has_secure_token`, `normalizes`, unique indexes and
foreign keys in the schema.
"""
import json
import os
import re
import sys

# ---------------------------------------------------------------- IR access


def node(e):
    return (e or {}).get("node") or {}


def lit(e):
    n = node(e)
    if n.get("kind") == "lit":
        return n["value"].get("value")
    return None


def camel_to_snake(name):
    s = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()


def lean_str(s):
    return json.dumps(s, ensure_ascii=False)


def ident(name):
    return f"«{name}»"


class Sources:
    def __init__(self, sources, root):
        self.sources = sources
        self.root = root.rstrip("/") + "/"

    def path(self, fid):
        p = self.sources[fid - 1]["path"]
        return p[len(self.root):] if p.startswith(self.root) else p

    def text(self, span):
        if not span or not span.get("file") or span["file"] > len(self.sources):
            return ""
        b = self.sources[span["file"] - 1].get("text", "").encode("utf-8")
        return b[span.get("start", 0):span.get("end", 0)].decode("utf-8", "replace")

    def loc(self, span, fallback=""):
        """`app/models/room.rb:21: has_many :messages, dependent: :destroy`."""
        if not span or not span.get("file") or span["file"] > len(self.sources):
            return fallback
        src = self.sources[span["file"] - 1]
        b = src.get("text", "").encode("utf-8")
        start, end = span.get("start", 0), span.get("end", 0)
        line = b[:start].decode("utf-8", "replace").count("\n") + 1
        snippet = re.sub(r"\s+", " ", b[start:end].decode("utf-8", "replace").strip())
        if len(snippet) > 100:
            snippet = snippet[:97] + "..."
        return f"{self.path(span['file'])}:{line}: {snippet}"

    def find(self, rel, pattern):
        """`path:line: text` of the first line in source `rel` matching pattern."""
        for s in self.sources:
            if s["path"].endswith(rel):
                for i, line in enumerate(s.get("text", "").splitlines(), 1):
                    if re.search(pattern, line):
                        return f"{rel}:{i}: {line.strip()[:100]}"
        return f"{rel}: {pattern}"


# ---------------------------------------------------------------- the app


class Table:
    def __init__(self, t):
        self.name = t["name"]
        self.columns = t["columns"]
        self.fks = t.get("foreign_keys", [])
        self.indexes = t.get("indexes", [])
        self.virtual = t.get("virtual_module")
        self.pk = next((c["name"] for c in self.columns if c["primary_key"]), None)

    def col(self, n):
        return next((c for c in self.columns if c["name"] == n), None)

    def colnames(self):
        names = [c["name"] for c in self.columns]
        if self.virtual:
            names = ["rowid"] + names
        return names


class Model:
    def __init__(self, m, app):
        self.name = m["name"]
        self.table_name = m["table"]
        self.enums = m.get("enums") or {}
        self.items = m["body"]
        self.assocs = [(it["assoc"], app.src.loc(it.get("span"))) for it in m["body"] if it["item"] == "association"]
        self.validations = [(it["validation"], app.src.loc(it.get("span"))) for it in m["body"] if it["item"] == "validation"]
        self.unknown = [it["expr"] for it in m["body"] if it["item"] == "unknown"]
        self.span = m.get("span")

    def assoc(self, name):
        return next((a for a, _ in self.assocs if a.get("name") == name), None)


class App:
    def __init__(self, doc):
        self.doc = doc
        a = doc["app"]
        self.a = a
        self.src = Sources(a.get("sources", []), doc.get("source", ""))
        self.tables = {n: Table(t) for n, t in a["schema"]["tables"].items()}
        self.models = {m["name"]: Model(m, self) for m in a["models"] if m["table"] in self.tables}
        self.by_table = {}
        for m in self.models.values():
            self.by_table.setdefault(m.table_name, m)
        self.ctrls = {c["name"]: c for c in a["controllers"]}
        self.views = {(v["name"], v["format"]) for v in a["views"]}
        self.concern_filters = a.get("concern_filters", {})
        self.routes = doc["routes"]
        self.skipped = []
        self.laws = []      # dicts: id, family, source, says, lean (hyp, concl, why)

    def skip(self, what, why):
        self.skipped.append((what, why))

    # -- associations
    def model_for_assoc(self, owner, a):
        cls = a.get("class_name") or a.get("target") or ""
        if isinstance(cls, dict):
            cls = cls.get("0") or ""
        if cls and cls in self.models:
            return self.models[cls]
        # has_many :messages -> Message ; belongs_to :room -> Room
        n = a.get("name", "")
        guess = "".join(p.capitalize() for p in (n[:-1] if a["kind"] in ("has_many",) and n.endswith("s") else n).split("_"))
        return self.models.get(guess)

    def fk_of(self, owner, a):
        fk = a.get("foreign_key")
        if fk:
            return fk
        if a["kind"] == "belongs_to":
            return a["name"] + "_id"
        return camel_to_snake(owner.name.split("::")[-1]) + "_id"


# ---------------------------------------------------------------- controllers


def ctrl_path(name):
    return "/".join(camel_to_snake(p) for p in name[: -len("Controller")].split("::"))


class Controllers:
    def __init__(self, app):
        self.app = app

    def chain(self, name):
        out = []
        c = self.app.ctrls.get(name)
        while c:
            out.append(c)
            c = self.app.ctrls.get(c.get("parent"))
        return list(reversed(out))   # root first

    def includes(self, c):
        """Concern names included by an `include` item, in order."""
        out = []
        for it in c["body"]:
            if it["item"] == "unknown":
                n = node(it["expr"])
                if n.get("kind") == "send" and n.get("method") == "include":
                    for arg in n.get("args", []):
                        an = node(arg)
                        if an.get("kind") == "const":
                            out.append((it, "::".join(an["path"])))
        return out

    def filter_items(self, c):
        """Filter dicts of controller c in declaration order, with concern
        filters spliced at their include (Roundhouse already splices those
        of ApplicationController; it leaves `include RoomScoped` in a
        subclass as an unknown item)."""
        spliced = {it["filter"].get("from_concern") for it in c["body"] if it["item"] == "filter"}
        out = []
        for it in c["body"]:
            if it["item"] == "filter":
                f = dict(it["filter"])
                f["cls"] = c["name"]
                out.append(f)
            elif it["item"] == "unknown":
                for _, cname in [x for x in self.includes({"body": [it]})]:
                    if cname in self.app.concern_filters and cname not in spliced:
                        for f in self.app.concern_filters[cname]:
                            f = dict(f)
                            f["cls"] = c["name"]
                            f["from_concern"] = cname
                            out.append(f)
        return out

    def filters_for(self, name, action):
        """The before/around filters that run for `action`, in order, after
        Rails' rules: a redeclared callback replaces the earlier one (its
        only/except conditions too), skip_before_action removes it for the
        actions it names, prepend puts it first."""
        chain = []
        for c in self.chain(name):
            for f in self.filter_items(c):
                applies = (not f.get("only") or action in f["only"]) and action not in (f.get("except") or [])
                if f["kind"] == "skip":
                    if applies:
                        chain = [x for x in chain if x["target"] != f["target"]]
                    continue
                if f["kind"] not in ("before", "around"):
                    continue
                chain = [x for x in chain if x["target"] != f["target"]]
                if applies:
                    if f.get("prepend"):
                        chain.insert(0, f)
                    else:
                        chain.append(f)
        return chain

    def methods(self, name):
        """name -> (action dict, public?, defining controller) over the chain."""
        out = {}
        for c in self.chain(name):
            public = True
            for it in c["body"]:
                if it["item"] == "private_marker":
                    public = False
                elif it["item"] == "action":
                    out[it["action"]["name"]] = (it["action"], public, c["name"])
        return out

    def method_text(self, name, meth):
        m = self.methods(name).get(meth)
        if not m:
            return ""
        return self.app.src.text(m[0]["body"].get("span"))

    def method_loc(self, name, meth):
        m = self.methods(name).get(meth)
        if not m:
            return ""
        return self.app.src.loc(m[0].get("name_span") or m[0]["body"].get("span"))

    def action_live(self, name, action):
        m = self.methods(name).get(action)
        if m and m[1]:
            return True
        return (f"{ctrl_path(name)}/{action}", "html") in self.app.views or \
               any(v[0] == f"{ctrl_path(name)}/{action}" for v in self.app.views)


# ---------------------------------------------------------------- State / mapping


def lean_state(app, tables):
    out = []
    for t in tables:
        tb = app.tables[t]
        sname = struct_name(t)
        fields = "\n".join(f"  {ident(c)} : Val" for c in tb.colnames())
        out.append(f"structure {sname} where\n{fields}\nderiving FromJson, BEq, Inhabited\n")
        key = "rowid" if tb.virtual else (tb.pk or tb.colnames()[0])
        out.append(f"instance : HasKey {sname} := ⟨(·.{ident(key)})⟩\n")
    out.append("structure State where\n" + "\n".join(f"  {ident(t)} : List {struct_name(t)}" for t in tables) +
               "\nderiving FromJson, BEq, Inhabited\n")
    ids = ", ".join(
        f'({lean_str(t)}, s.{ident(t)}.filterMap (·.{ident(app.tables[t].pk)}.int?))'
        for t in tables if app.tables[t].pk)
    out.append(f"def ids (s : State) : List (String × List Int) := [{ids}]\n")
    return "\n".join(out)


def struct_name(t):
    return "".join(p.capitalize() for p in t.split("_")) + "Row"


def mapping(app, tables):
    m = {"tables": {}}
    for t in tables:
        tb = app.tables[t]
        cols = tb.colnames()
        order = "rowid" if tb.virtual else (tb.pk or cols[0])
        m["tables"][t] = {"columns": cols,
                          "sql": f'SELECT {", ".join(chr(34) + c + chr(34) if c != "rowid" else "rowid" for c in cols)} FROM "{t}" ORDER BY {order}'}
    return m


# ---------------------------------------------------------------- laws


class Gen:
    def __init__(self, app):
        self.app = app
        self.C = Controllers(app)
        self.laws = []
        self.helpers = []

    def law(self, id, family, source, says, hyp, concl, why='""'):
        self.laws.append(dict(id=id, family=family, source=source, says=says, hyp=hyp, concl=concl, why=why))

    # ------------------------------------------------ schema-level

    def schema_laws(self, tables):
        app = self.app
        for t in tables:
            tb = app.tables[t]
            S = f"s.post.{ident(t)}"
            if tb.virtual:
                app.skip(f"schema.rb: create_virtual_table {t}", "virtual (FTS5) table: storage, ids and timestamps laws do not apply; read for hand-written laws only")
                continue
            # storage class / text form
            checks = []
            for c in tb.columns:
                k = c["col_type"]["kind"]
                v = f"r.{ident(c['name'])}"
                nn = "" if c["nullable"] else f"!{v}.isNull && "
                if k in ("integer", "big_int"):
                    checks.append(f"({nn}({v}.isNull || {v}.sort == \"integer\"))")
                elif k in ("string", "text", "json"):
                    checks.append(f"({nn}({v}.isNull || {v}.sort == \"text\"))")
                elif k == "date_time":
                    checks.append(f"({nn}({v}.isNull || (match {v} with | .text x => railsDatetimeText x | _ => false)))")
                elif k == "boolean":
                    checks.append(f"({nn}({v}.isNull || {v} == .int 0 || {v} == .int 1))")
                else:
                    checks.append(f"({nn}true)")
            cond = " && ".join(checks) or "true"
            self.law(f"inv.{t}.storage", "inv.T.storage", f"db/schema.rb: create_table \"{t}\" (column types, null: false)",
                     f"every {t} row has the storage class and text form Rails' SQLite adapter writes, and no NULL where null: false",
                     f"!{S}.isEmpty", f"{S}.all (fun r => {cond})",
                     f'match {S}.find? (fun r => !({cond})) with | some r => s!"row id={{r.{ident(tb.pk or tb.colnames()[0])}}}" | none => ""')
            if tb.pk:
                pk = ident(tb.pk)
                self.law(f"inv.{t}.id.fresh", "inv.T.id.fresh", f"db/schema.rb: create_table \"{t}\" (implicit id: INTEGER PRIMARY KEY AUTOINCREMENT)",
                         f"a new {t} row's id is larger than every {t} id seen before (no reuse)",
                         f"!(inserted s.pre.{ident(t)} {S}).isEmpty",
                         f"(inserted s.pre.{ident(t)} {S}).all (fun r => match r.{pk}.int? with | some i => i > ctx.maxId {lean_str(t)} | none => false)",
                         f's!"max id seen before: {{ctx.maxId {lean_str(t)}}}"')
            if tb.col("created_at") and tb.col("updated_at"):
                self.law(f"inv.{t}.timestamps.order", "inv.T.timestamps.order", f"db/schema.rb: create_table \"{t}\" (t.timestamps)",
                         f"every {t} row has updated_at ≥ created_at",
                         f"!{S}.isEmpty",
                         f"{S}.all (fun r => match r.created_at.ts?, r.updated_at.ts? with | some a, some b => b ≥ a | _, _ => true)")
            for ix in tb.indexes:
                if not ix.get("unique"):
                    continue
                cols = ix["columns"]
                key = "(" + ", ".join(f"toString r.{ident(c)}" for c in cols) + ")"
                self.law(f"inv.{t}.unique({','.join(cols)})", "inv.T.unique", f"db/schema.rb: t.index {cols}, unique: true ({t})",
                         f"no two {t} rows share ({', '.join(cols)}) (NULLs excepted, as in SQLite)",
                         f"!{S}.isEmpty",
                         f"let ks := ({S}.filter (fun r => {' && '.join(f'!r.{ident(c)}.isNull' for c in cols)})).map (fun r => {key}); ks.eraseDups.length == ks.length")
            for fk in tb.fks:
                col, to = fk.get("column"), fk.get("to_table")
                if not col or to not in tables:
                    continue
                self.law(f"inv.{t}.{col}.foreign_key", "inv.T.foreign_key", f"db/schema.rb: add_foreign_key \"{t}\", \"{to}\"" + (f", column: \"{col}\"" if col != to[:-1] + "_id" else ""),
                         f"every {t}.{col} names an existing {to} row",
                         f"!{S}.isEmpty",
                         f"{S}.all (fun r => r.{ident(col)}.isNull || hasIdV s.post.{ident(to)} r.{ident(col)})",
                         f'match {S}.find? (fun r => !(r.{ident(col)}.isNull || hasIdV s.post.{ident(to)} r.{ident(col)})) with | some r => s!"{t} id={{r.id}} {col}={{r.{ident(col)}}}" | none => ""')

    # ------------------------------------------------ model-level

    def model_laws(self, tables):
        app = self.app
        for m in app.models.values():
            t = m.table_name
            if t not in tables:
                app.skip(f"model {m.name}", f"table {t} is not read into the State")
                continue
            S = f"s.post.{ident(t)}"
            # enums
            for col, vals in m.enums.items():
                lits = []
                for _, v in vals:
                    lits.append(f".int {v['value']}" if v["kind"] == "int" else f".text {lean_str(v['value'])}")
                null_ok = (app.tables[t].col(col) or {}).get("nullable", False)
                self.law(f"inv.{t}.{col}.enum", "inv.T.enum", app.src.find(".rb", rf"enum\s+:{col}\b"),
                         f"every {t}.{col} is one of the declared enum values {[n for n, _ in vals]}",
                         f"!{S}.isEmpty",
                         f"{S}.all (fun r => {'r.' + ident(col) + '.isNull || ' if null_ok else ''}[{', '.join(lits)}].contains r.{ident(col)})",
                         f'match {S}.find? (fun r => ![{", ".join(lits)}].contains r.{ident(col)}) with | some r => s!"id={{r.id}} {col}={{r.{ident(col)}}}" | none => ""')
            for a, loc in m.assocs:
                self.assoc_laws(m, a, loc, tables)
            for v, loc in m.validations:
                self.validation_law(m, v, loc, tables)
            for e in m.unknown:
                self.unknown_model_item(m, e, tables)
        self.sti_laws(tables)

    def assoc_laws(self, m, a, loc, tables):
        app = self.app
        t = m.table_name
        kind = a["kind"]
        if a.get("polymorphic"):
            app.skip(loc, "polymorphic belongs_to: the target table is a column value; no law")
            return
        if a.get("through"):
            app.skip(loc, "has_many :through: no row of its own; used to resolve Current.user lookups")
            return
        target = app.model_for_assoc(m, a)
        if target is None or target.table_name not in tables:
            app.skip(loc, "target model or table not found in the State")
            return
        tt = target.table_name
        if kind == "belongs_to":
            fk = app.fk_of(m, a)
            if not app.tables[t].col(fk):
                app.skip(loc, f"foreign key column {fk} not in {t}")
                return
            if a.get("optional"):
                app.skip(loc, "optional: true; the foreign key may name nothing")
            else:
                self.law(f"inv.{t}.{fk}.belongs_to", "inv.T.belongs_to", loc,
                         f"every {t}.{fk} names an existing {tt} row (belongs_to is required)",
                         f"!s.post.{ident(t)}.isEmpty",
                         f"s.post.{ident(t)}.all (fun r => hasIdV s.post.{ident(tt)} r.{ident(fk)})",
                         f'match s.post.{ident(t)}.find? (fun r => !hasIdV s.post.{ident(tt)} r.{ident(fk)}) with | some r => s!"{t} id={{r.id}} {fk}={{r.{ident(fk)}}}" | none => ""')
            if a.get("touch"):
                # a write to a child moves its parent's updated_at forward
                self.law(f"{t}.{a['name']}.touch", "T.assoc.touch", loc,
                         f"when a {t} row is created, changed or destroyed, its {a['name']} ({tt}) — if it is still there — gets a later updated_at",
                         f"s.single && (touchedParents s.pre.{ident(t)} s.post.{ident(t)} (·.{ident(fk)})).any (fun p => hasIdV s.pre.{ident(tt)} p && hasIdV s.post.{ident(tt)} p)",
                         f"(touchedParents s.pre.{ident(t)} s.post.{ident(t)} (·.{ident(fk)})).all (fun p => match s.pre.{ident(tt)}.find? (·.id == p), s.post.{ident(tt)}.find? (·.id == p) with | some a, some b => (match a.updated_at.ts?, b.updated_at.ts? with | some x, some y => y > x | _, _ => false) | _, _ => true)")
        elif kind in ("has_many", "has_one"):
            dep = a.get("dependent")
            if not dep:
                return
            fk = app.fk_of(m, a)
            if not app.tables[tt].col(fk):
                app.skip(loc, f"foreign key column {fk} not in {tt}")
                return
            if dep in ("destroy", "delete_all", "delete", "destroy_async"):
                self.law(f"{t}.{a['name']}.dependent_{dep}", "T.assoc.dependent", loc,
                         f"when a {t} row is deleted, no {tt} row is left whose {fk} names it",
                         f"!(deleted s.pre.{ident(t)} s.post.{ident(t)}).isEmpty",
                         f"(deleted s.pre.{ident(t)} s.post.{ident(t)}).all (fun p => !s.post.{ident(tt)}.any (·.{ident(fk)} == p.id))")
            elif dep == "nullify":
                self.law(f"{t}.{a['name']}.dependent_nullify", "T.assoc.dependent", loc,
                         f"when a {t} row is deleted, every {tt} row that named it has {fk} NULL",
                         f"!(deleted s.pre.{ident(t)} s.post.{ident(t)}).isEmpty",
                         f"(deleted s.pre.{ident(t)} s.post.{ident(t)}).all (fun p => !s.post.{ident(tt)}.any (·.{ident(fk)} == p.id))")
            else:
                app.skip(loc, f"dependent: {dep} not handled")

    def validation_law(self, m, v, loc, tables):
        app = self.app
        t = m.table_name
        attr = v.get("attribute")
        rules = v.get("rules", [])
        if not rules:
            app.skip(loc, "`validates ..., <custom validator>: true` (EachValidator): app code, no declared rule")
            return
        for r in rules:
            k = r.get("kind")
            if k == "custom":
                app.skip(loc, "custom `validate :method`: app code, no declared rule")
                continue
            if k == "format":
                app.skip(loc, "format: (regex) not evaluated: the Lean evaluator has no regex engine")
                continue
            col = app.tables[t].col(attr) if attr else None
            if col is None:
                app.skip(loc, f"{k} on {attr}: not a column of {t} (attachment or virtual attribute)")
                continue
            if k == "presence":
                self.law(f"inv.{t}.{attr}.presence", "inv.T.presence", loc,
                         f"every stored {t}.{attr} is not blank? (nil or only Unicode White_Space)",
                         f"!s.post.{ident(t)}.isEmpty", f"s.post.{ident(t)}.all (fun r => !railsBlank r.{ident(attr)})")
            elif k == "length":
                mn, mx, is_ = r.get("min", r.get("minimum")), r.get("max", r.get("maximum")), r.get("is")
                if not all(isinstance(x, int) or x is None for x in (mn, mx, is_)):
                    app.skip(loc, "length bound is a constant expression the generator does not evaluate")
                    continue
                o = lambda x: f"(some {x})" if x is not None else "none"
                self.law(f"inv.{t}.{attr}.length", "inv.T.length", loc, f"every stored {t}.{attr} has a length within the declared bounds",
                         f"!s.post.{ident(t)}.isEmpty", f"s.post.{ident(t)}.all (fun r => lengthOk r.{ident(attr)} {o(mn)} {o(mx)} {o(is_)} false)")
            elif k == "uniqueness":
                self.law(f"inv.{t}.{attr}.uniqueness", "inv.T.uniqueness", loc, f"no two {t} rows share {attr}",
                         f"!s.post.{ident(t)}.isEmpty",
                         f"let ks := s.post.{ident(t)}.map (toString ·.{ident(attr)}); ks.eraseDups.length == ks.length")
            else:
                app.skip(loc, f"validation kind {k} not handled")

    def unknown_model_item(self, m, e, tables):
        app = self.app
        n = node(e)
        meth = n.get("method")
        loc = app.src.loc(e.get("span"))
        t = m.table_name
        args = [lit(x) for x in n.get("args", [])]
        if meth == "has_rich_text":
            name = args[0] if args else "body"
            if "action_text_rich_texts" in tables:
                self.law(f"{t}.{name}.rich_text", "T.has_rich_text", loc,
                         f"when a {t} row is deleted, its rich text {name} goes with it (no orphaned action_text_rich_texts row)",
                         f"!(deleted s.pre.{ident(t)} s.post.{ident(t)}).isEmpty",
                         f"(deleted s.pre.{ident(t)} s.post.{ident(t)}).all (fun p => !s.post.action_text_rich_texts.any (fun x => x.record_type == .text {lean_str(m.name)} && x.record_id == p.id && x.name == .text {lean_str(name)}))")
                self.law(f"inv.{t}.{name}.rich_text.belongs", "T.has_rich_text", loc,
                         f"every action_text_rich_texts row with record_type {m.name} names an existing {t} row",
                         f"s.post.action_text_rich_texts.any (·.record_type == .text {lean_str(m.name)})",
                         f"s.post.action_text_rich_texts.all (fun x => x.record_type != .text {lean_str(m.name)} || hasIdV s.post.{ident(t)} x.record_id)")
        elif meth == "has_secure_token":
            col = args[0] if args and isinstance(args[0], str) else "token"
            self.law(f"inv.{t}.{col}.secure_token", "T.has_secure_token", loc,
                     f"every {t}.{col} is a 24-character base58 token (has_secure_token's default)",
                     f"!s.post.{ident(t)}.isEmpty",
                     f"s.post.{ident(t)}.all (fun r => match r.{ident(col)} with | .text x => x.length == 24 && x.toList.all (fun c => c.isAlphanum && !\"0OIl\".toList.contains c) | _ => false)")
        elif meth == "normalizes":
            src = app.src.text(e.get("span"))
            col = args[0]
            if re.search(r"\.presence\s*\}", src):
                self.law(f"inv.{t}.{col}.normalizes_presence", "T.normalizes", loc,
                         f"{t}.{col} is never stored blank: `normalizes ... it.presence` turns a blank into nil",
                         f"!s.post.{ident(t)}.isEmpty", f"s.post.{ident(t)}.all (fun r => r.{ident(col)}.isNull || !railsBlank r.{ident(col)})")
            else:
                app.skip(loc, "normalizes with a block other than `it.presence`: not evaluated")
        elif meth in ("include", "attribute", "attr_accessor", "primary_abstract_class", None):
            pass
        elif meth in ("has_one_attached", "has_many_attached", "validates"):
            app.skip(loc, "Active Storage attachment: uploads are not driven")
        elif meth in ("after_create_commit", "after_destroy_commit", "after_update_commit", "before_create", "before_update"):
            app.skip(loc, "callback with a block: its effect is app code; covered only by hand-written laws where it matters")
        elif meth in ("broadcasts_refreshes", "broadcasts_to", "broadcasts"):
            app.skip(loc, "broadcast declaration: Turbo Stream broadcasts are not observed (cable laws not built this round)")
        else:
            app.skip(loc, f"`{meth}` not turned into a law")

    def sti_laws(self, tables):
        """Subclasses of a model whose table has a `type` column (STI): the
        IR does not list them as models, so they are found in the sources
        (`class Rooms::Open < Room`)."""
        app = self.app
        for m in app.models.values():
            t = m.table_name
            if t not in tables or not app.tables[t].col("type"):
                continue
            subs, locs = [], []
            for s in app.src.sources:
                for i, line in enumerate(s.get("text", "").splitlines(), 1):
                    mm = re.match(rf"\s*class\s+([\w:]+)\s*<\s*{re.escape(m.name)}\s*$", line)
                    if mm and "/app/models/" in s["path"]:
                        subs.append(mm.group(1))
                        locs.append(f"{app.src.path(app.src.sources.index(s) + 1)}:{i}")
            if subs:
                vals = ", ".join(f".text {lean_str(x)}" for x in subs)
                self.law(f"inv.{t}.type.sti", "inv.T.sti", f"STI: {', '.join(f'class {x} < {m.name}' for x in subs)} ({', '.join(locs)})",
                         f"every {t}.type names one of the subclasses {subs}",
                         f"!s.post.{ident(t)}.isEmpty", f"s.post.{ident(t)}.all (fun r => [{vals}].contains r.type)")

    # ------------------------------------------------ route-level

    def live_routes(self):
        out, seen = [], set()
        for r in self.app.routes:
            key = f"{r['verb']} {r['path']}"
            if key in seen:
                continue
            seen.add(key)
            c = r["controller"]
            if c not in self.app.ctrls:
                self.app.skip(f"route {key} → {c}#{r['action']}", "controller not in the IR (engine or framework controller)")
                continue
            if not self.C.action_live(c, r["action"]):
                self.app.skip(f"route {key} → {c}#{r['action']}", "no such action and no template: Rails answers 404; no law")
                continue
            out.append(dict(r, key=key))
        return out

    def route_laws(self, routes):
        app, C = self.app, self.C
        self.law("http.no_server_error", "http.no_server_error", "Rails-wide: an action that raises answers 500",
                 "no response to a request outside the live route table is a 5xx or a dropped connection",
                 "!(s.reqs.all (fun q => liveRoutes.contains q.route))",
                 "(List.zip s.reqs s.resps).all (fun (q, p) => liveRoutes.contains q.route || p.status < 500)",
                 's!"statuses {s.resps.map (·.status)}"')
        for r in routes:
            key, c, action, verb = r["key"], r["controller"], r["action"], r["verb"]
            filters = C.filters_for(c, action)
            targets = [f["target"] for f in filters]
            on = f"onRoute s {lean_str(key)}"
            rloc = f"config/routes.rb → {c}#{action}"
            needs_auth = "require_authentication" in targets
            self.law(f"no_server_error {key}", "no_server_error", f"{rloc} (an action that raises answers 500)",
                     "no response to this route is a 5xx or a dropped connection",
                     f"s.reqs.any (·.route == {lean_str(key)})",
                     f"(List.zip s.reqs s.resps).all (fun (q, p) => q.route != {lean_str(key)} || p.status < 500)",
                     's!"statuses {s.resps.map (·.status)}"')
            if verb == "GET":
                self.law(f"get.readonly {key}", "get.readonly", f"{rloc} (GET is safe)",
                         "a GET changes no row", on, "s.pre == s.post", "diffSummary s.pre s.post")
            else:
                fl = next((f for f in filters if f["target"] == "verify_authenticity_token"), None)
                if fl:
                    self.law(f"csrf {key}", "csrf", app.src.loc(fl.get("target_span")) or "protect_from_forgery",
                             "a write from a cross-site page (Sec-Fetch-Site: cross-site) is refused with 422 and changes nothing",
                             f"{on} && s.req.site == \"cross-site\" && !s.req.bot && (authed s.pre s.req || !{str(needs_auth).lower()})",
                             "s.resp.status == 422 && s.pre == s.post", "diffSummary s.pre s.post")
                self.law(f"refused.unchanged {key}", "refused.unchanged", f"{rloc} (a 4xx is a refusal)",
                         "a 4xx answer leaves the database unchanged",
                         f"{on} && s.resp.status ≥ 400 && s.resp.status < 500", "s.pre == s.post", "diffSummary s.pre s.post")
            if needs_auth:
                fl = next(f for f in filters if f["target"] == "require_authentication")
                self.law(f"auth.required {key}", "auth.required", app.src.loc(fl.get("target_span")),
                         "a request without a signed-in active user's session is redirected to /session/new and changes nothing",
                         f"{on} && !s.req.bot && !authed s.pre s.req" + (" && !validBotKey s.pre ((s.req.param \"bot_key\").getD \"\")" if "bot_key" in r["path_params"] else ""),
                         "s.resp.status == 302 && endsWith s.resp.location \"/session/new\" && s.pre == s.post",
                         "diffSummary s.pre s.post")
            if "redirect_signed_in_user_to_root" in targets:
                fl = next(f for f in filters if f["target"] == "redirect_signed_in_user_to_root")
                self.law(f"auth.signed_out_only {key}", "auth.signed_out_only", app.src.loc(fl.get("target_span")),
                         "a signed-in user is redirected to / and nothing changes",
                         f"{on} && authed s.pre s.req && s.req.site != \"cross-site\"",
                         "s.resp.status == 302 && endsWith s.resp.location \"/\" && s.pre == s.post", "diffSummary s.pre s.post")
            # deny_bots refuses requests *authenticated* by a bot key, and bot
            # authentication happens only inside require_authentication: where
            # that filter is skipped, a bot key authenticates nothing
            # (over-claim found against Rails; README).
            if "deny_bots" in targets and needs_auth and targets.index("require_authentication") < targets.index("deny_bots"):
                fl = next(f for f in filters if f["target"] == "deny_bots")
                self.law(f"deny_bots {key}", "deny_bots", app.src.loc(fl.get("target_span")),
                         "a request authenticated by a bot key is refused with 403 and changes nothing",
                         f"{on} && s.req.bot && botActive s.pre s.req.actor",
                         "s.resp.status == 403 && s.pre == s.post", "diffSummary s.pre s.post")
            # authorization
            if "ensure_can_administer" in targets:
                self.admin_law(r, filters, on)
            if "ensure_permission_to_create_rooms" in targets:
                pass  # hand-written (room creation restriction), see Hand.lean
            # lookups that refuse
            for f in filters:
                self.lookup_law(r, f, filters, on)

    def admin_law(self, r, filters, on):
        app, C = self.app, self.C
        c = r["controller"]
        txt = C.method_text(c, "ensure_can_administer").strip()
        loc = C.method_loc(c, "ensure_can_administer")
        key = r["key"]
        if txt == "true":
            app.skip(f"{loc} ({key})", "ensure_can_administer is overridden to allow every member: no authorization law")
            return
        m = re.search(r"can_administer\?\((@\w+)\)", txt)
        if not m:
            if "can_administer?" in txt:
                self.law(f"admin.only {key}", "admin.only", loc,
                         "a signed-in user who is not an administrator is refused with 403 and nothing changes (can_administer? with no record)",
                         f"{on} && plain s.pre s.req && !isAdmin s.pre (actorId s.pre s.req)",
                         "s.resp.status == 403 && s.pre == s.post", "diffSummary s.pre s.post")
            else:
                app.skip(f"{loc} ({key})", "ensure_can_administer body not recognised")
            return
        ivar = m.group(1)[1:]
        model = app.models.get("".join(p.capitalize() for p in ivar.split("_")))
        idp = next((p for p in (f"{ivar}_id", "id") if p in r["path_params"]), None)
        if model is None or idp is None or not app.tables[model.table_name].col("creator_id"):
            app.skip(f"{loc} ({key})", f"can_administer?(@{ivar}): record table/param/creator not resolved")
            return
        t = model.table_name
        self.law(f"admin.or_creator {key}", "admin.or_creator", loc + "  +  app/models/user/role.rb: administrator? || self == record&.creator",
                 f"a signed-in user who is neither an administrator nor the {ivar}'s creator does not succeed and changes nothing",
                 f"{on} && plain s.pre s.req && !isAdmin s.pre (actorId s.pre s.req) && (match s.req.paramInt {lean_str(idp)} with | some i => (findId s.pre.{ident(t)} i).any (fun x => x.creator_id != .int (actorId s.pre s.req)) | none => false)",
                 "!s.resp.success && s.pre == s.post", "diffSummary s.pre s.post")

    def lookup_law(self, r, f, filters, on):
        """Lookups in before_action filters that refuse on a miss:
        `Model.find(params[:p])` (404 on an absent id), `@parent.assoc.find(...)`
        (404 for a row of another parent), and `Current.user.<assoc>.find(_by)…`
        (refused when the row is not reachable through the user's
        association)."""
        app, C = self.app, self.C
        c, key = r["controller"], r["key"]
        meth = f["target"]
        txt = C.method_text(c, meth)
        if not txt:
            return
        loc = C.method_loc(c, meth)
        # Current.user.<assoc>.find_by!(room_id: params[:room_id]) / find_by(id: ...) / find(params[...])
        m = re.search(r"Current\.user\.(\w+)\.find(?:_by!?)?\(\s*(?:(\w+):\s*)?params\[:(\w+)\](?:\s*\|\|\s*params\[:(\w+)\])?", txt)
        via_scope = None
        if not m and "room_scope" in txt:
            # RoomsController#set_room: room_scope.find_by(id: params[:room_id] || params[:id]);
            # each subclass narrows room_scope
            scope_txt = C.method_text(c, "room_scope").strip()
            sm = re.match(r"Current\.user\.(\w+)((?:\.\w+)*)$", scope_txt)
            pm = re.search(r"find_by\(\s*(\w+):\s*params\[:(\w+)\](?:\s*\|\|\s*params\[:(\w+)\])?", txt)
            if sm and pm:
                m = (sm.group(1), pm.group(1), pm.group(2), pm.group(3))
                via_scope = (sm.group(2) or "").lstrip(".")
                loc = loc + "  +  " + C.method_loc(c, "room_scope") + f": {scope_txt}"
        elif m:
            m = (m.group(1), m.group(2) or "id", m.group(3), m.group(4))
        if m:
            assoc, col, p1, p2 = m
            p = p1 if p1 in r["path_params"] else (p2 if p2 in r["path_params"] else None)
            path = self.assoc_path("User", assoc)
            if p is None or path is None:
                app.skip(f"{loc} ({key})", f"Current.user.{assoc} lookup: parameter or association path not resolved")
                return
            reach = f"reach_{assoc}"
            self.ensure_reach(reach, path)
            extra = ""
            if via_scope:
                if via_scope == "without_directs":
                    extra = " && (findId s.pre.rooms i).any (·.type != .text \"Rooms::Direct\")"
                elif via_scope == "directs":
                    extra = " && (findId s.pre.rooms i).any (·.type == .text \"Rooms::Direct\")"
                else:
                    app.skip(f"{loc} ({key})", f"scope .{via_scope} not modelled")
                    return
            target_col = col
            ok = f"(match s.req.paramInt {lean_str(p)} with | some i => {reach} s.pre (actorId s.pre s.req) {lean_str(target_col)} i{extra} | none => false)"
            fam = "scoped.current_user" if not via_scope else "scoped.current_user.type"
            self.law(f"{fam} {key}", fam, loc,
                     f"a {p} not reachable through Current.user.{assoc}{('.' + via_scope) if via_scope else ''} is refused (no 2xx) and changes nothing",
                     f"{on} && plain s.pre s.req && !{ok}",
                     "!s.resp.success && s.pre == s.post", "diffSummary s.pre s.post")
            return
        # Model.find(params[:p]) / Model.active.find(params[:p] ...)
        m = re.search(r"@\w+\s*=\s*([A-Z]\w*)((?:\.\w+)*)\.find\(\s*params\[:(\w+)\]", txt)
        if m:
            model = app.models.get(m.group(1))
            scope = m.group(2).lstrip(".")
            p = m.group(3)
            if model is None or p not in r["path_params"]:
                return
            t = model.table_name
            if t not in self.tables:
                app.skip(f"{loc} ({key})", f"{model.name}.find: table {t} not read into the State")
                return
            if scope == "active" and app.tables[t].col("status"):
                exists = f"(findId s.pre.{ident(t)} i).any (·.status == .int 0)"
                says = f"an id that names no active {model.name} is refused (no 2xx) and changes nothing"
            elif scope == "active_bots":
                exists = f"(findId s.pre.{ident(t)} i).any (fun x => x.status == .int 0 && x.role == .int 2)"
                says = f"an id that names no active bot is refused (no 2xx) and changes nothing"
            elif scope == "":
                exists = f"hasId s.pre.{ident(t)} i"
                says = f"an id that names no {model.name} is refused (no 2xx) and changes nothing"
            else:
                app.skip(f"{loc} ({key})", f"{model.name}.{scope}.find: scope not modelled")
                return
            self.law(f"not_found {key} :{p}", "not_found", loc, says,
                     f"{on} && (plain s.pre s.req || s.req.bot) && (match s.req.paramInt {lean_str(p)} with | some i => !({exists}) | none => true)",
                     "!s.resp.success && s.pre == s.post", "diffSummary s.pre s.post")
            return
        # @room.messages.find(params[:id])
        m = re.search(r"@(\w+)\.(\w+)\.find\(\s*params\[:(\w+)\]", txt)
        if m:
            parent, assoc, p = m.groups()
            pm = app.models.get("".join(x.capitalize() for x in parent.split("_")))
            a = pm.assoc(assoc) if pm else None
            target = app.model_for_assoc(pm, a) if a else None
            pp = next((q for q in (f"{parent}_id", "id") if q in r["path_params"] and q != p), None)
            if target is None or p not in r["path_params"] or pp is None:
                return
            t, fk = target.table_name, app.fk_of(pm, a)
            self.law(f"scoped_find {key} :{p}", "scoped_find", loc,
                     f"a {p} that names no {target.name} of this {parent} (absent, or another {parent}'s) is refused (no 2xx) and changes nothing",
                     f"{on} && plain s.pre s.req && (match s.req.paramInt {lean_str(p)}, s.req.paramInt {lean_str(pp)} with | some i, some j => !((findId s.pre.{ident(t)} i).any (·.{ident(fk)} == .int j)) | _, _ => false)",
                     "!s.resp.success && s.pre == s.post", "diffSummary s.pre s.post")

    def assoc_path(self, model_name, assoc):
        """Resolve User.<assoc> to a list of hops (table, from_col, to_col):
        has_many memberships → [("memberships", "user_id", "id")];
        rooms through memberships → + [("rooms", "id", "room_id")]."""
        app = self.app
        m = app.models.get(model_name)
        a = m.assoc(assoc) if m else None
        if a is None:
            return None
        if a.get("through"):
            base = self.assoc_path(model_name, a["through"])
            if base is None:
                return None
            mid = app.model_for_assoc(m, m.assoc(a["through"]))
            src_name = a.get("source") or assoc
            if mid is None:
                return None
            # source on the intermediate model: belongs_to (room) or has_many (messages)
            sa = mid.assoc(src_name) or mid.assoc(src_name.rstrip("s")) or mid.assoc(src_name + "s")
            if sa is None:
                # through a has_many :through on the intermediate (rooms → messages): look on its target
                return None
            tgt = app.model_for_assoc(mid, sa)
            if tgt is None:
                return None
            if sa["kind"] == "belongs_to":
                return base + [(tgt.table_name, "id", app.fk_of(mid, sa))]
            return base + [(tgt.table_name, app.fk_of(mid, sa), "id")]
        tgt = app.model_for_assoc(m, a)
        if tgt is None:
            return None
        return [(tgt.table_name, app.fk_of(m, a), "id")]

    def ensure_reach(self, name, path):
        if any(h[0] == name for h in self.helpers):
            return
        # reach s u col v: some row at the end of the path, reachable from user u, has column col = v
        lines = [f"def {name} (s : State) (u : Int) (col : String) (v : Int) : Bool :="]
        keys = "[Val.int u]"
        body = []
        for i, (t, fromc, toc) in enumerate(path):
            rows = f"rows{i}"
            prev = keys
            if fromc == "id":
                # previous rows carry toc pointing here: keys are values of the previous hop's toc
                body.append(f"  let {rows} := s.{ident(t)}.filter (fun r => {prev}.contains r.id)")
            else:
                body.append(f"  let {rows} := s.{ident(t)}.filter (fun r => {prev}.contains (colOf{struct_name(t)} r {lean_str(fromc)}))")
            nxt = path[i + 1] if i + 1 < len(path) else None
            if nxt:
                ncol = nxt[2] if nxt[1] == "id" else "id"
                keys = f"({rows}.map (fun r => colOf{struct_name(t)} r {lean_str(ncol)}))"
            last = (t, rows)
        body.append(f"  {last[1]}.any (fun r => colOf{struct_name(last[0])} r col == .int v)")
        self.helpers.append((name, "\n".join(lines + body)))

    # ------------------------------------------------ output

    def emit(self, outdir, tables, routes):
        app = self.app
        os.makedirs(outdir, exist_ok=True)
        L = []
        L.append("/- Generated by gen/lawgen.py from Roundhouse's IR. Do not edit. -/")
        L.append("import Lawgen.Core\nopen Lean Lawgen\n\nnamespace App\n")
        L.append(lean_state(app, tables))
        # column accessors by name (used by association-path helpers)
        for t in tables:
            tb = app.tables[t]
            arms = "\n".join(f"  | {lean_str(c)} => r.{ident(c)}" for c in tb.colnames())
            L.append(f"def colOf{struct_name(t)} (r : {struct_name(t)}) (c : String) : Val :=\n  match c with\n{arms}\n  | _ => .null\n")
        L.append(PRELUDE)
        L.append("def liveRoutes : List String := [" + ", ".join(lean_str(r["key"]) for r in routes) + "]\n")
        for _, code in self.helpers:
            L.append(code + "\n")
        L.append("def laws : List (Law State) := [")
        body = []
        for lw in self.laws:
            body.append("  { id := %s, source := %s, says := %s,\n    hyp := fun ctx s => let _ := ctx; %s,\n    concl := fun ctx s => let _ := ctx; %s,\n    why := fun ctx s => let _ := ctx; %s }" % (
                lean_str(lw["id"]), lean_str(lw["source"]), lean_str(lw["says"]), lw["hyp"], lw["concl"], lw["why"]))
        L.append(",\n".join(body))
        L.append("]\n\nend App\n")
        open(os.path.join(outdir, "App.lean"), "w").write("\n".join(L))
        json.dump(mapping(app, tables), open(os.path.join(outdir, "mapping.json"), "w"), indent=1)
        json.dump([{k: r[k] for k in ("key", "verb", "path", "controller", "action", "path_params")} |
                   {"filters": [f["target"] for f in self.C.filters_for(r["controller"], r["action"])]} for r in routes],
                  open(os.path.join(outdir, "routes.json"), "w"), indent=1)
        fams = {}
        for lw in self.laws:
            fams.setdefault(lw["family"], []).append(lw)
        with open(os.path.join(outdir, "laws.md"), "w") as f:
            f.write(f"# Generated laws ({len(self.laws)})\n\n| family | n |\n|---|---|\n")
            for k, v in fams.items():
                f.write(f"| `{k}` | {len(v)} |\n")
            f.write("\n")
            for lw in self.laws:
                f.write(f"* **`{lw['id']}`** — {lw['says']}  \n  from: `{lw['source']}`\n")
        with open(os.path.join(outdir, "skipped.md"), "w") as f:
            f.write(f"# Declarations seen and not turned into laws ({len(app.skipped)})\n\n")
            reasons = {}
            for what, why in app.skipped:
                reasons.setdefault(why, []).append(what)
            for why, whats in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
                f.write(f"## {why} ({len(whats)})\n\n")
                for w in whats:
                    f.write(f"* `{w}`\n")
                f.write("\n")
        return fams


PRELUDE = r'''
/-! ## Conventions the generator recognised

* Rails 8 authentication: a `sessions` table whose row the session cookie
  names, `user_id` to `users`; `Authentication::SessionLookup` signs in only
  an active user's session (`user&.active?`, users.status = 0).
* `BlockBannedRequests`: a non-GET from an address in `bans.ip_address`
  is refused before anything else runs.
* `User::Role`: administrator is `users.role = 1`.
-/

def sessionOf (s : State) (sid : Int) : Option SessionsRow := s.sessions.find? (·.id == .int sid)
def userOf (s : State) (uid : Int) : Option UsersRow := s.users.find? (·.id == .int uid)

/-- The user a request acts as, by the server's own records: the user of
    the session its cookie names, or (bot key) the bot it names. -/
def actorUser (s : State) (r : Req) : Option UsersRow :=
  if r.bot then userOf s r.actor
  else (sessionOf s r.sid).bind (fun x => x.user_id.int?.bind (userOf s))

def actorId (s : State) (r : Req) : Int := ((actorUser s r).bind (·.id.int?)).getD 0

/-- Signed in as an active user (SessionLookup: `user&.active?`). -/
def authed (s : State) (r : Req) : Bool :=
  !r.bot && r.sid != 0 && (actorUser s r).any (·.status == .int 0)

/-- `User.authenticate_bot`: "ID-TOKEN" names an active bot whose bot_token is TOKEN. -/
def validBotKey (s : State) (key : String) : Bool :=
  match key.splitOn "-" with
  | [i, t] => !t.isEmpty && (match i.toInt? with
      | some n => s.users.any (fun u => u.id == .int n && u.role == .int 2 && u.status == .int 0 && u.bot_token == .text t)
      | none => false)
  | _ => false

def bannedIp (s : State) (ip : String) : Bool := s.bans.any (·.ip_address == .text ip)

def isAdmin (s : State) (uid : Int) : Bool := (userOf s uid).any (·.role == .int 1)

def botActive (s : State) (uid : Int) : Bool := (userOf s uid).any (fun u => u.role == .int 2 && u.status == .int 0)

/-- A request that reaches the controller's own filters: signed in, sent
    same-origin, not from a banned address (for writes), to the main server. -/
def plain (s : State) (r : Req) : Bool :=
  authed s r && r.site != "cross-site" && !(r.verb != "GET" && bannedIp s r.ip) && r.server == "main"

def onRoute (s : Step State) (k : String) : Bool :=
  s.single && s.req.route == k && s.req.server == "main"

def endsWith (s suf : String) : Bool := suf.toList.isSuffixOf s.toList


/-- Parents (by foreign key value) of rows inserted, changed or deleted. -/
def touchedParents {R : Type} [HasKey R] [BEq R] (pre post : List R) (fk : R → Val) : List Val :=
  ((inserted pre post) ++ (deleted pre post) ++ (changed pre post).map (·.2)).map fk |>.eraseDups

def tableDiff {R : Type} [HasKey R] [BEq R] (name : String) (pre post : List R) : List String :=
  let i := (inserted pre post).map HasKey.key
  let d := (deleted pre post).map HasKey.key
  let c := (changed pre post).map (fun (a, _) => HasKey.key a)
  (if i.isEmpty then [] else [s!"{name} inserted {i}"]) ++
  (if d.isEmpty then [] else [s!"{name} deleted {d}"]) ++
  (if c.isEmpty then [] else [s!"{name} changed {c}"])
'''


def main():
    doc = json.load(open(sys.argv[1]))
    outdir = sys.argv[2]
    app = App(doc)
    g = Gen(app)
    skip_tables = {"active_storage_attachments", "active_storage_blobs", "active_storage_variant_records",
                   "imports", "import_origins"}
    tables = [t for t in sorted(app.tables) if t not in skip_tables]
    g.tables = tables
    for t in sorted(skip_tables & set(app.tables)):
        app.skip(f"db/schema.rb: create_table \"{t}\"", "not read into the State: attachments and imports are not driven")
    g.schema_laws(tables)
    g.model_laws(tables)
    routes = g.live_routes()
    g.route_laws(routes)
    # diffSummary over every table in the State
    diff = " ++ ".join(f"tableDiff {lean_str(t)} a.{ident(t)} b.{ident(t)}" for t in tables)
    global PRELUDE
    PRELUDE += f"\ndef diffSummary (a b : State) : String := String.intercalate \"; \" ({diff})\n"
    fams = g.emit(outdir, tables, routes)
    print(f"lawgen: {len(g.laws)} laws in {len(fams)} families; {len(routes)} live routes; {len(app.skipped)} declarations skipped → {outdir}")


if __name__ == "__main__":
    main()
