"""Adapter for upstream Campfire revisions older than the header-only CSRF
change (0f5d0b2), such as 90b3300, the revision the Rust port's
`reference/` submodule pins and the verification repo's bin/seed uses.

Those revisions protect writes with an authenticity token. The driver sends
what a browser sends (Sec-Fetch-Site, Origin) but never scrapes tokens, so
against them every write would be refused. This adapter adds one more
harness-only initializer (active only under LAWGEN_HARNESS=1) that swaps
the token check for the header-only check later Rails ships
(actionpack request_forgery_protection.rb `verified_via_header_only?`):
same-origin / same-site pass, cross-site fails, a missing header passes
only over plain HTTP; the Origin check stays. Everything else is the Rails
adapter. The Rust port's own CSRF check is the same idea (its README:
"Sec-Fetch-Site replaces tokens"), so this makes the reference comparable
with the port on the csrf laws instead of failing every write.

These revisions also run jobs outside Puma (Procfile: `resque-pool`), so
the main instance gets a resque-pool beside it, on the run's own Redis.

Revisions that already have header-only CSRF but still run jobs through
resque-pool (c8f74a0, Roundhouse's pinned revision) get only the latter.

Set CAMPFIRE_RUBY_BIN to the Ruby the revision wants (3.4 for 90b3300).
"""
import os
import subprocess

from adapters import rails

HEADER_ONLY = """\
# Written by lawgen's rails_upstream adapter; not part of Campfire.
# Backports Rails' header-only forgery check (Sec-Fetch-Site) in place of the
# authenticity token, so the token-less driver can drive this revision.
if ENV["LAWGEN_HARNESS"] == "1"
  ActiveSupport.on_load(:action_controller_base) do
    prepend(Module.new do
      private def verified_request?
        return true if !protect_against_forgery? || request.get? || request.head?
        site = request.headers["Sec-Fetch-Site"].to_s.downcase.presence
        ok = case site
             when "same-origin", "same-site" then true
             when nil then !request.ssl?
             else false
             end
        valid_request_origin? && ok
      end
    end)
  end
end
"""


class Target(rails.Target):
    name = "rails_upstream"

    def prepare(self, log, seed):
        path = os.path.join(self.app, "config/initializers/zz_lawgen_header_only_csrf.rb")
        auth = open(os.path.join(self.app, "app/controllers/concerns/authentication.rb")).read()
        if "header_only" in auth:
            pass   # the revision has header-only CSRF already (c8f74a0 and later): leave it alone
        elif not os.path.exists(path) or open(path).read() != HEADER_ONLY:
            open(path, "w").write(HEADER_ONLY)
        super().prepare(log, seed)

    def start(self, port, log, redis_port, smtp_port, base_url, cached=True):
        p = super().start(port, log, redis_port, smtp_port, base_url, cached)
        if cached:
            e = self.env()
            e.update({"LAWGEN_HARNESS": "1", "REDIS_URL": f"redis://127.0.0.1:{redis_port}",
                      "SMTP_ADDRESS": "127.0.0.1", "SMTP_PORT": str(smtp_port), "BASE_URL": base_url,
                      "FORK_PER_JOB": "false", "INTERVAL": "0.1"})
            # one worker (resque-pool.yml asks for half the cores, per instance)
            pool = os.path.join(self.work, "resque-pool-1.yml")
            if not os.path.exists(pool):
                open(pool, "w").write("default: 1\n")
            lf = open(log, "a")
            lf.write("\n$ resque-pool\n")
            lf.flush()
            self.procs.append(subprocess.Popen(f"exec bundle exec resque-pool -c {pool}", shell=True, cwd=self.app, env=e, stdout=lf,
                                               stderr=subprocess.STDOUT, start_new_session=True))
        return p
