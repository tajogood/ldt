"""접속 기록과 서버 생애 기록 — 서버가 왜·언제 죽었는지 나중에 알 수 있게.

- 접속 기록: 요청마다 IP·시각·주소·응답 코드·걸린 시간·브라우저를 모아 5초마다 한꺼번에 저장한다.
  DB(access_log)와 파일(data/logs/access.log) 두 곳에 남긴다 → DB가 죽어 있어도 파일에는 남는다.
  정적 파일(/static)과 관리 화면 자체(/admindash, /api/admin)는 기록하지 않는다.
- 생애 기록(server_event): 시작 / 정상 종료 / 비정상 종료(추정) / 멈춤(맥 잠자기 등) / DB 끊김·복구 / 서버 오류.
  · 1분마다 '살아 있음'을 data/logs/alive.json 에 적는다. 다음에 켜질 때 정상 종료 기록이 없으면
    "마지막으로 살아 있던 시각"과 함께 비정상 종료로 남긴다.
  · 살아 있음 간격이 3분 넘게 벌어지면(프로세스가 얼어 있었음 = 대개 맥 잠자기) 멈춤으로 남긴다.
  · 같은 때 DB에 접속해 보고, 끊기거나 다시 붙으면 기록한다(DB가 없을 때의 기록은 붙으면 넣는다).
  · 5분마다 부하·디스크 여유·메모리를 data/logs/health.log 에 한 줄씩(최근 3000줄).
- 보관: 접속 기록 ACCESS_KEEP_DAYS(기본 180)일.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timedelta, timezone

from . import db
from .settings import ROOT

LOG_DIR = ROOT / "data" / "logs"
ALIVE = LOG_DIR / "alive.json"
ACCESS_FILE = LOG_DIR / "access.log"
HEALTH_FILE = LOG_DIR / "health.log"
KST = timezone(timedelta(hours=9))
KEEP_DAYS = int(os.environ.get("ACCESS_KEEP_DAYS", "180"))
BEAT = 60                      # 살아 있음 간격(초)
GAP = 180                      # 이보다 길게 비면 '멈춤'
SKIP = ("/static/", "/admindash", "/api/admin", "/favicon")
PAGES = ("/", "/daily", "/admindash")

_buf: deque = deque(maxlen=50000)       # (table, row) — DB가 죽어 있으면 여기 쌓였다가 붙으면 들어간다
_lock = threading.Lock()
state: dict = {"started": None, "db_ok": None, "last_beat": None, "thread": False}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")


def via_tunnel(request) -> bool:
    """클라우드플레어 터널(또는 프록시)을 거쳐 들어온 요청인가 — 터널은 늘 CF-Connecting-IP 를 붙인다."""
    h = request.headers
    return bool(h.get("cf-connecting-ip") or h.get("cf-ray") or h.get("x-forwarded-for"))


def client_ip(request) -> tuple[str, str | None]:
    ip = request.client.host if request.client else "?"
    h = request.headers
    fwd = h.get("cf-connecting-ip") or h.get("x-forwarded-for") or h.get("x-real-ip")
    if fwd and (ip.startswith(("127.", "10.", "192.168.", "172.")) or ip in ("::1", "localhost")):
        ip = fwd.split(",")[0].strip()       # 터널·프록시 뒤면 실제 접속자 주소(터널은 늘 127.0.0.1 로 들어오므로)
    return ip, fwd


def record(request, status: int, ms: int) -> None:
    path = request.url.path
    if path.startswith(SKIP) or path == "/config.js":
        return
    ip, fwd = client_ip(request)
    ts = _now()
    q = request.url.query
    row = {"ts": ts, "day": ts.astimezone(KST).strftime("%Y-%m-%d"), "ip": ip[:64], "fwd": (fwd or None) and fwd[:200],
           "method": request.method[:8], "path": (path + ("?" + q if q else ""))[:300], "status": status, "ms": ms,
           "page": path in PAGES, "ua": (request.headers.get("user-agent") or "")[:300],
           "referer": (request.headers.get("referer") or "")[:300] or None}
    _buf.append(("access_log", row))


def event(kind: str, message: str = "") -> None:
    ts = _now()
    _buf.append(("server_event", {"ts": ts, "kind": kind, "message": message[:2000]}))
    _write_line(LOG_DIR / "events.log", f"{_iso(ts)}\t{kind}\t{message}")
    print(f"[서버기록] {kind} {message}", flush=True)


def _write_line(path, line: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line.replace("\n", " ") + "\n")
    except Exception:
        pass


def flush() -> int:
    """모아 둔 기록을 파일과 DB에 쓴다. DB가 안 되면 남겨 두었다가 다음에."""
    with _lock:
        items = list(_buf)
        if not items:
            return 0
        lines = [f"{_iso(r['ts'])}\t{r['ip']}\t{r['method']}\t{r['status']}\t{r['ms']}ms\t{r['path']}\t{r['ua']}"
                 for t, r in items if t == "access_log" and not r.get("_filed")]
        if lines:
            try:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                with open(ACCESS_FILE, "a", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
            except Exception:
                pass
            for t, r in items:
                r["_filed"] = True
        try:
            with db.session() as con:
                for tbl in ("access_log", "server_event"):
                    rows = [{k: v for k, v in r.items() if not k.startswith("_")} for t, r in items if t == tbl]
                    if rows:
                        con.con.execute(db.TABLES[tbl].insert(), rows)
            for _ in items:
                _buf.popleft()
            return len(items)
        except Exception:
            return 0


def _read_alive() -> dict | None:
    try:
        return json.loads(ALIVE.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_alive(clean: bool = False) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        ALIVE.write_text(json.dumps({"pid": os.getpid(), "started": state["started"], "last": _now().isoformat(),
                                     "clean_stop": clean}), encoding="utf-8")
    except Exception:
        pass


def _db_ping() -> tuple[bool, str]:
    try:
        with db.session() as con:
            con.scalar("SELECT 1")
        return True, ""
    except Exception as e:
        return False, str(e).splitlines()[0][:300]


def _health() -> str:
    parts = []
    try:
        l1, l5, _ = os.getloadavg()
        parts.append(f"load {l1:.2f}/{l5:.2f}")
    except Exception:
        pass
    try:
        du = shutil.disk_usage(ROOT)
        parts.append(f"disk free {du.free / 2**30:.1f}GB ({du.free / du.total:.0%})")
    except Exception:
        pass
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        parts.append(f"rss max {rss / (2**20 if os.uname().sysname == 'Darwin' else 2**10):.0f}MB")
    except Exception:
        pass
    parts.append(f"threads {threading.active_count()}")
    return " · ".join(parts)


def _trim_health() -> None:
    try:
        lines = HEALTH_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > 3000:
            HEALTH_FILE.write_text("\n".join(lines[-3000:]) + "\n", encoding="utf-8")
    except Exception:
        pass


def beat(now: datetime | None = None) -> None:
    """살아 있음 한 번: 멈춤 감지 · DB 확인 · 기록 쓰기."""
    now = now or _now()
    last = state.get("last_beat")
    if last and (now - last).total_seconds() > GAP:
        event("pause", f"{_iso(last)} ~ {_iso(now)} ({(now - last).total_seconds() / 60:.0f}분) 동안 서버가 멈춰 있었습니다 "
                       f"— 대개 맥 잠자기(또는 프로세스 정지)")
    state["last_beat"] = now
    ok, err = _db_ping()
    if ok != state.get("db_ok"):
        if not ok:
            event("db_down", f"DB 접속 실패: {err} — Docker/ldt-db 가 꺼졌을 수 있습니다")
        elif state.get("db_ok") is False:
            event("db_up", "DB 다시 연결됨")
        state["db_ok"] = ok
    state["db_error"] = err or None
    _write_alive()
    flush()


def _loop() -> None:
    n = 0
    while True:
        try:
            time.sleep(5)
            n += 5
            flush()
            if n % BEAT == 0:
                beat()
            if n % 300 == 0:
                _write_line(HEALTH_FILE, f"{_iso(_now())}\t{_health()}\tdb {'ok' if state.get('db_ok') else 'DOWN'}")
            if n % 86400 == 0:
                _trim_health()
                prune()
        except Exception:
            traceback.print_exc()


def prune() -> None:
    try:
        with db.session() as con:
            con.execute("DELETE FROM access_log WHERE ts < ?", [_now() - timedelta(days=KEEP_DAYS)])
    except Exception:
        pass


def start() -> None:
    """서버 시작 때 한 번: 지난 실행이 어떻게 끝났는지 남기고, 기록 스레드를 띄운다."""
    if state.get("thread"):
        return
    state["thread"] = True
    state["started"] = _now().isoformat()
    prev = _read_alive()
    if prev and not prev.get("clean_stop"):
        try:
            last = datetime.fromisoformat(prev["last"])
            event("crash", f"지난 실행(시작 {_iso(datetime.fromisoformat(prev['started']))})이 정상 종료 기록 없이 끝났습니다. "
                           f"마지막으로 살아 있던 시각 {_iso(last)} — 강제 종료·터미널 닫힘·맥 재부팅/전원 꺼짐 가능성")
        except Exception:
            event("crash", "지난 실행이 정상 종료 기록 없이 끝났습니다")
    event("start", f"서버 시작 (pid {os.getpid()})")
    state["last_beat"] = _now()
    ok, err = _db_ping()
    state["db_ok"] = ok
    if not ok:
        event("db_down", f"시작 때 DB 접속 실패: {err}")
    _write_alive()
    _prune_once = threading.Thread(target=prune, daemon=True)
    _prune_once.start()
    threading.Thread(target=_loop, name="access-log", daemon=True).start()


def stop() -> None:
    event("stop", "정상 종료")
    flush()
    _write_alive(clean=True)


def error(request, exc: BaseException) -> None:
    tb = traceback.format_exception_only(type(exc), exc)[-1].strip()
    event("error", f"{request.method} {request.url.path} → {tb}"[:2000])


# ── 관리 화면 자료 ──────────────────────────────────────────────────────
def summary(days: int = 30) -> dict:
    flush()
    since_day = (datetime.now(KST).date() - timedelta(days=days - 1)).isoformat()
    week = _now() - timedelta(days=7)
    today = datetime.now(KST).strftime("%Y-%m-%d")
    with db.session() as con:
        daily = con.rows("SELECT day, COUNT(*) AS req, SUM(CASE WHEN page THEN 1 ELSE 0 END) AS pages, "
                         "COUNT(DISTINCT ip) AS ips FROM access_log WHERE day >= ? GROUP BY day ORDER BY day", [since_day])
        ips = con.rows("SELECT ip, COUNT(*) AS req, SUM(CASE WHEN page THEN 1 ELSE 0 END) AS pages, MIN(ts) AS first, MAX(ts) AS last, "
                       "SUM(CASE WHEN status >= 500 THEN 1 ELSE 0 END) AS errors FROM access_log WHERE ts >= ? "
                       "GROUP BY ip ORDER BY last DESC LIMIT 100", [week])
        events = con.rows("SELECT ts, kind, message FROM server_event ORDER BY ts DESC LIMIT 200")
        t = con.rows("SELECT COUNT(*) AS req, COUNT(DISTINCT ip) AS ips, SUM(CASE WHEN page THEN 1 ELSE 0 END) AS pages, "
                     "SUM(CASE WHEN status >= 500 THEN 1 ELSE 0 END) AS errors FROM access_log WHERE day = ?", [today])[0]
    have = {r["day"]: r for r in daily}            # 접속 없는 날도 0으로 채워 30일 막대가 고르게
    start = datetime.now(KST).date() - timedelta(days=days - 1)
    daily = [have.get(d, {"day": d, "req": 0, "pages": 0, "ips": 0})
             for d in ((start + timedelta(days=i)).isoformat() for i in range(days))]
    for r in ips + events:
        for k in ("first", "last", "ts"):
            if r.get(k) is not None:
                r[k] = _iso(_aware(r[k]))
    try:
        health = HEALTH_FILE.read_text(encoding="utf-8").splitlines()[-48:]
    except Exception:
        health = []
    started = datetime.fromisoformat(state["started"]) if state.get("started") else None
    return {"started": started and _iso(started),
            "uptime_min": started and int((_now() - started).total_seconds() // 60),
            "db_ok": state.get("db_ok"), "db_error": state.get("db_error"),
            "last_beat": state.get("last_beat") and _iso(state["last_beat"]),
            "today": {k: int(v or 0) for k, v in t.items()}, "daily": daily, "ips": ips, "events": events,
            "health": list(reversed(health)), "pending": len(_buf), "now": _iso(_now())}


def _aware(v) -> datetime:
    d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def recent(ip: str | None = None, limit: int = 200, offset: int = 0, pages_only: bool = False) -> list[dict]:
    flush()
    w, p = [], []
    if ip:
        w.append("ip = ?")
        p.append(ip)
    if pages_only:
        w.append("page = ?")
        p.append(True)
    where = ("WHERE " + " AND ".join(w)) if w else ""
    with db.session() as con:
        rows = con.rows(f"SELECT ts, ip, method, path, status, ms, page, ua, referer FROM access_log {where} "
                        f"ORDER BY ts DESC LIMIT ? OFFSET ?", p + [min(max(limit, 1), 1000), max(offset, 0)])
    for r in rows:
        r["ts"] = _iso(_aware(r["ts"]))
    return rows
