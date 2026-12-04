use actix_web::HttpRequest;
use chrono::{DateTime, Days};
use serde::Deserialize;

#[derive(Deserialize)]
struct Profile {
    profile: String,
    condition: String,
    intensity: u32,
}

fn applies(request: &HttpRequest, mechanism: &str) -> bool {
    let Some(trace) = request.headers().get("traceparent").and_then(|v| v.to_str().ok()) else {
        return false;
    };
    let Some(region) = trace.get(3..11).and_then(|prefix| match prefix {
        "6546560a" => Some("region-a"),
        "6546560b" => Some("region-b"),
        _ => None,
    }) else {
        return false;
    };
    let Some(sample) = trace.get(26..34).and_then(|part| u32::from_str_radix(part, 16).ok()) else {
        return false;
    };
    let Ok(bytes) = std::fs::read("/sre-bench/profile.json") else {
        return false;
    };
    let Ok(profile) = serde_json::from_slice::<Profile>(&bytes) else {
        return false;
    };
    profile.profile == mechanism
        && profile.condition == region
        && matches!(profile.intensity, 10 | 20 | 30)
        && sample % 100 < profile.intensity
}

pub fn legacy_schema(request: &HttpRequest) -> bool {
    applies(request, "shipping-mixed-schema")
}

pub fn delivery_date(request: &HttpRequest) -> Option<String> {
    let header = |name| request.headers().get(name)?.to_str().ok();
    let instant = header("x-sre-bench-dispatch-epoch")?.parse::<i64>().ok()?;
    let offset = header("x-sre-bench-dispatch-offset")?.parse::<i64>().ok()?;
    if !(1_700_000_000..=2_100_000_000).contains(&instant) || !matches!(offset, 480 | -480) {
        return None;
    }
    let offset = if applies(request, "shipping-date-boundary") { 0 } else { offset };
    let local = DateTime::from_timestamp(instant + offset * 60, 0)?.date_naive();
    Some(local.checked_add_days(Days::new(2))?.format("%Y-%m-%d").to_string())
}
