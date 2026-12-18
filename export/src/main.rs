//! rh-export APP — print Roundhouse's ingested App (declarations) plus the
//! flattened, dispatched route table as one JSON document on stdout.
use roundhouse::dialect::HttpMethod;
use serde_json::{json, Value};

fn verb(m: HttpMethod) -> &'static str {
    match m {
        HttpMethod::Get => "GET",
        HttpMethod::Post => "POST",
        HttpMethod::Put => "PUT",
        HttpMethod::Patch => "PATCH",
        HttpMethod::Delete => "DELETE",
        _ => "OTHER",
    }
}

fn main() {
    roundhouse::stack::run(|| {
        let dir = std::env::args().nth(1).unwrap_or_else(|| ".".into());
        let app = roundhouse::ingest::ingest_app(std::path::Path::new(&dir)).unwrap_or_else(|e| {
            eprintln!("rh-export: ingest failed: {e:?}");
            std::process::exit(1)
        });
        let routes: Vec<Value> = roundhouse::lower::routes::flatten_routes(&app)
            .into_iter()
            .map(|r| {
                json!({
                    "verb": verb(r.method),
                    "path": r.path,
                    "controller": r.controller.0.as_str(),
                    "action": r.action.as_str(),
                    "name": if r.named { Value::String(r.as_name.clone()) } else { Value::Null },
                    "path_params": r.path_params,
                })
            })
            .collect();
        let out = json!({
            "source": dir,
            "roundhouse_version": roundhouse::version::describe(),
            "app": serde_json::to_value(&app).expect("serialize App"),
            "routes": routes,
        });
        println!("{}", serde_json::to_string(&out).unwrap());
    })
}
