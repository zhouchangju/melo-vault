use extism_pdk::{config, plugin_fn, FnResult, Json};
use serde_json::{json, Value};
use std::{
    fs::OpenOptions,
    io::Write,
    time::{SystemTime, UNIX_EPOCH},
};

#[derive(Clone, Copy)]
enum Callback {
    NowPlaying,
    Scrobble,
    PlaybackReport,
}

fn authorized(request: &Value) -> FnResult<bool> {
    let Some(user) = request["username"].as_str().filter(|user| !user.is_empty()) else {
        return Ok(false);
    };
    Ok(config::get("username")?.is_some_and(|allowed| allowed.eq_ignore_ascii_case(user)))
}

fn append(request: &Value, callback: Callback) -> FnResult<()> {
    if !authorized(request)? {
        return Ok(());
    }
    let track = &request["track"];
    let Some(nav_id) = track["id"].as_str().filter(|id| !id.is_empty()) else {
        return Ok(());
    };
    let now_ms = u64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis())?;
    let reported_ms = || request["timestamp"].as_u64()?.checked_mul(1000);
    let (kind, timestamp_ms, position_ms, state, player_id) = match callback {
        Callback::NowPlaying => (
            "now_playing",
            now_ms,
            request["position"]
                .as_u64()
                .and_then(|s| s.checked_mul(1000)),
            None,
            None,
        ),
        Callback::Scrobble => (
            "scrobble",
            reported_ms().ok_or_else(|| extism_pdk::Error::msg("missing event timestamp"))?,
            None,
            None,
            None,
        ),
        Callback::PlaybackReport => (
            "playback_report",
            reported_ms().ok_or_else(|| extism_pdk::Error::msg("missing event timestamp"))?,
            request["positionMs"].as_u64(),
            request["state"].as_str(),
            request["playerId"].as_str().filter(|id| !id.is_empty()),
        ),
    };
    let duration_ms = track["duration"]
        .as_f64()
        .filter(|seconds| *seconds >= 0.0)
        .map(|seconds| (seconds * 1000.0).round() as u64);
    let event = json!({
        "version": 1,
        "username": request["username"],
        "nav_id": nav_id,
        "kind": kind,
        "timestamp_ms": timestamp_ms,
        "duration_ms": duration_ms,
        "position_ms": position_ms,
        "state": state,
        "player_id": player_id,
    });
    // One append operation keeps workers from interleaving lines. The leading
    // newline lets the next event follow an interrupted write in the same file.
    let line = format!("\n{event}\n");
    let day = now_ms / 86_400_000;
    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(format!("/storage/events-{day}.jsonl"))?;
    file.write_all(line.as_bytes())?;
    Ok(())
}

#[plugin_fn]
pub fn nd_scrobbler_is_authorized(Json(request): Json<Value>) -> FnResult<Json<bool>> {
    Ok(Json(authorized(&request)?))
}

#[plugin_fn]
pub fn nd_scrobbler_now_playing(Json(request): Json<Value>) -> FnResult<()> {
    append(&request, Callback::NowPlaying)
}

#[plugin_fn]
pub fn nd_scrobbler_scrobble(Json(request): Json<Value>) -> FnResult<()> {
    append(&request, Callback::Scrobble)
}

#[plugin_fn]
pub fn nd_scrobbler_playback_report(Json(request): Json<Value>) -> FnResult<()> {
    append(&request, Callback::PlaybackReport)
}
