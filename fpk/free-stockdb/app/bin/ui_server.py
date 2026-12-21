#!/usr/bin/env python3
"""Lightweight desktop UI & safe sync scheduler for native Free-StockDB on fnOS.

Zero third-party dependencies (Python 3.11+ stdlib only).
Serves status/controls on port 7898 and coordinates safe incremental syncs
for the standalone upstream stockdb engine on port 7899.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VAR_DIR = Path(os.environ.get("FREE_STOCKDB_VAR", "/var/apps/free-stockdb/var"))
BIN_DIR = Path(os.environ.get("FREE_STOCKDB_BIN", "/var/apps/free-stockdb/target/bin"))
UI_DIR = Path(os.environ.get("FREE_STOCKDB_UI_DIR", "/var/apps/free-stockdb/target/ui"))
UI_PORT = int(os.environ.get("FREE_STOCKDB_UI_PORT", "7898"))
ENGINE_PORT = int(os.environ.get("FREE_STOCKDB_ENGINE_PORT", "7899"))

SYNC_LOG = VAR_DIR / "sync.log"
ENGINE_LOG = VAR_DIR / "log.txt"
UI_LOG = VAR_DIR / "ui.log"
SCHEDULE_FILE = VAR_DIR / "sync_schedule.txt"
LAST_AUTO_FILE = VAR_DIR / "last_auto_sync.txt"
SYNC_URL_FILE = VAR_DIR / "sync_url.txt"
ENGINE_PID_FILE = VAR_DIR / "stockdb.pid"
CURRENT_FILE = VAR_DIR / "data1" / "CURRENT"
CURRENT_BAK_FILE = VAR_DIR / "CURRENT.last_good"
UPDATER_BIN = BIN_DIR / "数据更新"

_sync_lock = threading.Lock()
_sync_state: dict = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "last_ok": None,
    "last_trigger": None,
    "last_duration_sec": None,
    "last_note": None,
}
_stop_event = threading.Event()


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _append_sync_log(line: str) -> None:
    SYNC_LOG.parent.mkdir(parents=True, exist_ok=True)
    with SYNC_LOG.open("a", encoding="utf-8", errors="replace") as f:
        f.write(f"{_now_str()}  {line}\n")


def _read_schedule() -> str:
    """Return schedule string ('HH:MM' or 'disabled'). Default '15:50'."""
    if not SCHEDULE_FILE.exists():
        return "15:50"
    raw = SCHEDULE_FILE.read_text(encoding="utf-8", errors="replace").strip()
    if not raw or raw.lower() in ("off", "false", "disabled", "none"):
        return "disabled"
    if re.fullmatch(r"\d{2}:\d{2}", raw):
        hh, mm = int(raw[:2]), int(raw[3:])
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return raw
    return "15:50"


def _write_schedule(value: str) -> str:
    val = value.strip()
    if val.lower() in ("off", "false", "disabled", "none", ""):
        norm = "disabled"
    elif re.fullmatch(r"\d{2}:\d{2}", val) and 0 <= int(val[:2]) <= 23 and 0 <= int(val[3:]) <= 59:
        norm = val
    else:
        raise ValueError("时间格式需为 HH:MM（如 15:50）或 disabled")
    SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
    SCHEDULE_FILE.write_text(norm + "\n", encoding="utf-8")
    return norm


def _read_sync_urls() -> list[str]:
    if not SYNC_URL_FILE.exists():
        return []
    lines = []
    for raw in SYNC_URL_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
        if s and not s.startswith("#"):
            lines.append(s)
    return lines


def _engine_pid_alive() -> int | None:
    if not ENGINE_PID_FILE.exists():
        return None
    try:
        pid = int(ENGINE_PID_FILE.read_text(encoding="utf-8", errors="replace").strip())
        os.kill(pid, 0)
        return pid
    except Exception:
        return None


def _engine_get(query: str, timeout: float = 2.0) -> bytes | None:
    url = f"http://127.0.0.1:{ENGINE_PORT}/{query}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return None


def _engine_json(cmd: str, t: str, timeout: float = 3.0):
    raw = _engine_get(f"?cmd={urllib.parse.quote(cmd)}&t={urllib.parse.quote(t)}&json=1", timeout=timeout)
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None


_catalog_lock = threading.Lock()
_catalog_cache: dict = {"at": 0.0, "val": None}


def _fmt_d8(val) -> str:
    s = str(val or "").strip()
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s or "-"


def _recent_yms(n: int = 4) -> list[str]:
    now = datetime.now()
    yms: list[str] = []
    cur = now.replace(day=15)
    for _ in range(n):
        ym = cur.strftime("%Y%m")
        if ym not in yms:
            yms.append(ym)
        cur = (cur - timedelta(days=28)).replace(day=15)
    return yms


def build_catalog(force: bool = False) -> dict:
    """Probe live datasets, instrument breakdown, time ranges and core fields."""
    now_mono = time.monotonic()
    with _catalog_lock:
        if not force and _catalog_cache["val"] is not None and now_mono - _catalog_cache["at"] < 60.0:
            return _catalog_cache["val"]

    recent_yms = _recent_yms(4)

    # 1. 股票代码分类统计
    codes_obj = _engine_json("get", "股票代码", timeout=4.0)
    buckets: dict[str, int] = {}
    if isinstance(codes_obj, dict):
        for k, v in codes_obj.items():
            buckets[str(k)] = len(v) if isinstance(v, (list, dict)) else 0
    a_share = sum(buckets.get(p, 0) for p in ("6", "0", "3", "9"))
    etf_fund = sum(buckets.get(p, 0) for p in ("5", "1"))
    instruments = {
        "available": isinstance(codes_obj, dict) and sum(buckets.values()) > 0,
        "total": sum(buckets.values()),
        "a_share_total": a_share,
        "etf_fund_total": etf_fund,
        "buckets": [
            {"prefix": "6", "label": "沪主板 / 科创板", "group": "A股", "count": buckets.get("6", 0)},
            {"prefix": "0", "label": "深主板", "group": "A股", "count": buckets.get("0", 0)},
            {"prefix": "3", "label": "创业板", "group": "A股", "count": buckets.get("3", 0)},
            {"prefix": "9", "label": "北交所", "group": "A股", "count": buckets.get("9", 0)},
            {"prefix": "5", "label": "沪市 ETF / 基金", "group": "ETF", "count": buckets.get("5", 0)},
            {"prefix": "1", "label": "深市 ETF / 基金", "group": "ETF", "count": buckets.get("1", 0)},
        ],
    }

    datasets: list[dict] = []

    # 2. 日k:* (A股 + ETF 日频 K 线)
    daily_latest = None
    daily_ym = recent_yms[0]
    daily_fields: list[str] = []
    for ym in recent_yms:
        rows = _engine_json("vals", f"日k:000001:{ym}*", timeout=3.0)
        if isinstance(rows, list) and rows:
            daily_ym = ym
            last_row = rows[-1] if isinstance(rows[-1], dict) else {}
            daily_latest = str(last_row.get("date") or "")
            daily_fields = [str(k) for k in last_row.keys()]
            break
    daily_earliest = None
    for ym in ("200001", "200501", "201001", "201501", "202001"):
        rows = _engine_json("vals", f"日k:000001:{ym}*", timeout=3.0)
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            daily_earliest = str(rows[0].get("date") or "")
            break
    etf_daily = _engine_json("vals", f"日k:510300:{daily_ym}*", timeout=2.5)
    etf_daily_ok = isinstance(etf_daily, list) and len(etf_daily) > 0
    datasets.append({
        "id": "daily",
        "name": "全市场日 K 线",
        "prefix": "日k:{code}:{YYYYMMDD}",
        "available": bool(daily_latest),
        "coverage": f"{_fmt_d8(daily_earliest)} ~ {_fmt_d8(daily_latest)}" if daily_latest else "未检测到数据",
        "scale": f"{a_share:,} 只 A 股" + (f" + {etf_fund:,} 只 ETF/基金" if etf_daily_ok else ""),
        "fields": "OHLCV · 换手 · 涨跌幅 · 振幅 · 量比 · PE/PB · 总/流通市值 · ST" + (f"（{len(daily_fields)} 字段）" if daily_fields else ""),
        "tier": "data + data1",
        "sample_query": f"cmd=vals&t={urllib.parse.quote(f'日k:000001:{daily_ym}*')}",
    })

    # 3. 分钟k:* (1 分钟 K 线)
    min_bars_day = 0
    min_latest_date = daily_latest or ""
    if min_latest_date:
        mrows = _engine_json("vals", f"分钟k:000001:{min_latest_date}*", timeout=3.0)
        if isinstance(mrows, list):
            min_bars_day = len(mrows)
    min_earliest = None
    for d in ("20210104", "20220104", "20230103", "20240102", "20240701", "20250102", "20260105"):
        mrows = _engine_json("vals", f"分钟k:000001:{d}*", timeout=2.5)
        if isinstance(mrows, list) and mrows and isinstance(mrows[0], dict):
            min_earliest = str(mrows[0].get("date") or d)[:8]
            break
    etf_min = _engine_json("vals", f"分钟k:510300:{min_latest_date}*", timeout=2.5) if min_latest_date else None
    etf_min_ok = isinstance(etf_min, list) and len(etf_min) > 0
    datasets.append({
        "id": "minute",
        "name": "1 分钟高频 K 线",
        "prefix": "分钟k:{code}:{YYYYMMDDHHMMSS}",
        "available": min_bars_day > 0,
        "coverage": f"{_fmt_d8(min_earliest)} ~ {_fmt_d8(min_latest_date)}" if min_bars_day > 0 else "未检测到数据",
        "scale": f"约 {min_bars_day} 根/股/日" + ("（含 ETF 1m）" if etf_min_ok else ""),
        "fields": "1m OHLC · 成交量 · 成交额（主存储空间主要占比）",
        "tier": "data + data1",
        "sample_query": f"cmd=vals&t={urllib.parse.quote(f'分钟k:000001:{min_latest_date}*')}" if min_latest_date else "",
    })

    # 4. 资金流:* (日频主力/超大单/大中小单资金流)
    flow_latest = None
    flow_ym = daily_ym
    flow_fields: list[str] = []
    for ym in recent_yms:
        frows = _engine_json("vals", f"资金流:000001:{ym}*", timeout=2.5)
        if isinstance(frows, list) and frows and isinstance(frows[-1], dict):
            flow_ym = ym
            flow_latest = str(frows[-1].get("date") or "")
            flow_fields = [str(k) for k in frows[-1].keys()]
            break
    flow_earliest = None
    for ym in ("202001", "202101", "202201", "202301", "202401", "202501", "202601"):
        frows = _engine_json("vals", f"资金流:000001:{ym}*", timeout=2.5)
        if isinstance(frows, list) and frows and isinstance(frows[0], dict):
            flow_earliest = str(frows[0].get("date") or "")
            break
    datasets.append({
        "id": "moneyflow",
        "name": "全市场资金流向",
        "prefix": "资金流:{code}:{YYYYMMDD}",
        "available": bool(flow_latest),
        "coverage": f"{_fmt_d8(flow_earliest)} ~ {_fmt_d8(flow_latest)}" if flow_latest else "未检测到数据",
        "scale": f"日频资金流（{len(flow_fields)} 字段）" if flow_fields else "日频资金流",
        "fields": "主力净额 (main_net) · 超大单 · 大单 · 中单 · 小单净流入",
        "tier": "data1",
        "sample_query": f"cmd=vals&t={urllib.parse.quote(f'资金流:000001:{flow_ym}*')}",
    })

    # 5. 复权:* (分红送转除权事件与累计复权因子)
    fq_rows = _engine_json("get", "复权:000001", timeout=2.5)
    fq_cnt = len(fq_rows) if isinstance(fq_rows, list) else 0
    fq_first = fq_rows[0][0].split(":")[-1] if fq_cnt > 0 and isinstance(fq_rows[0], list) else None
    fq_last = fq_rows[-1][0].split(":")[-1] if fq_cnt > 0 and isinstance(fq_rows[-1], list) else None
    datasets.append({
        "id": "adjust",
        "name": "除权除息与复权因子",
        "prefix": "复权:{code}:{YYYYMMDD}",
        "available": fq_cnt > 0,
        "coverage": f"{_fmt_d8(fq_first)} ~ {_fmt_d8(fq_last)}（平安银行 {fq_cnt} 次）" if fq_cnt > 0 else "未检测到数据",
        "scale": "全市场历史分红送转事件",
        "fields": "每股分红 (div) · 送股 (give) · 转增 (trans) · 单次倍率 (mult) · 累计因子 (cum)",
        "tier": "data + data1",
        "sample_query": f"cmd=get&t={urllib.parse.quote('复权:000001')}",
    })

    # 6. 股票代码 (代码表)
    datasets.append({
        "id": "codes",
        "name": "全市场标的码表",
        "prefix": "股票代码",
        "available": instruments["available"],
        "coverage": "实时快照",
        "scale": f"共 {instruments['total']:,} 只（A股 {a_share:,} · ETF/基金 {etf_fund:,}）",
        "fields": "按首字符分桶（6 沪 / 0 深 / 3 创 / 9 北 / 5 沪ETF / 1 深ETF）",
        "tier": "data + data1",
        "sample_query": f"cmd=get&t={urllib.parse.quote('股票代码')}",
    })

    # 7. 退市:* (退市证券与历史序号记录)
    delist_keys = _engine_json("keys", "退市:*", timeout=3.0)
    delist_cnt = len(delist_keys) if isinstance(delist_keys, list) else 0
    delist_first = str(delist_keys[0]) if delist_cnt > 0 else ""
    datasets.append({
        "id": "delist",
        "name": "退市与历史状态记录",
        "prefix": "退市:seq:*",
        "available": delist_cnt > 0,
        "coverage": f"共 {delist_cnt:,} 条键值记录" if delist_cnt > 0 else "无记录",
        "scale": f"{delist_first} ~ {delist_keys[-1]}" if delist_cnt > 1 else (delist_first or "-"),
        "fields": "退市标的序列化状态记录",
        "tier": "data + data1",
        "sample_query": f"cmd=get&t={urllib.parse.quote(delist_first)}" if delist_first else "",
    })

    # 8. mydb 本地私有库（如 hk日k 等）
    hk_latest = None
    hk_ym = recent_yms[0]
    for ym in recent_yms:
        hrows = _engine_json("vals", f"hk日k:00700:{ym}*", timeout=2.0)
        if isinstance(hrows, list) and hrows and isinstance(hrows[-1], dict):
            hk_ym = ym
            hk_latest = str(hrows[-1].get("date") or "")
            break
    mydb_st = _dir_stats(VAR_DIR / "mydb")
    datasets.append({
        "id": "mydb",
        "name": "mydb 私有存储空间",
        "prefix": "hk日k:* / 自定义:*",
        "available": mydb_st["files"] > 0 or bool(hk_latest),
        "coverage": f"港股日K至 {_fmt_d8(hk_latest)}" if hk_latest else "本地读写 KV 空间",
        "scale": f"{mydb_st['files']} 个数据库文件（{mydb_st['size_gb']} GB）",
        "fields": "引擎内置可写私有库（港股日K及外部写入表）",
        "tier": "mydb",
        "sample_query": f"cmd=vals&t={urllib.parse.quote(f'hk日k:00700:{hk_ym}*')}" if hk_latest else "",
    })

    result = {
        "updated_at": _now_str(),
        "instruments": instruments,
        "datasets": datasets,
    }
    with _catalog_lock:
        _catalog_cache["at"] = time.monotonic()
        _catalog_cache["val"] = result
    return result


def _probe_engine_latest() -> dict:
    """An engine responding to the code list may still lack recent daily data."""
    codes = _engine_json("get", "股票代码", timeout=2.0)
    if not isinstance(codes, dict) or not any(codes.values()):
        return {"alive": False, "latest_date": None}

    today = datetime.now().strftime("%Y%m%d")
    for ym in _recent_yms(4):
        rows = _engine_json("vals", f"日k:000001:{ym}*", timeout=2.0)
        dates = []
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict) or str(row.get("code")) != "000001":
                continue
            stamp = str(row.get("date") or "")
            if len(stamp) != 8 or not stamp.startswith(ym) or stamp > today:
                continue
            try:
                datetime.strptime(stamp, "%Y%m%d")
            except ValueError:
                continue
            dates.append(stamp)
        if dates:
            return {"alive": True, "latest_date": max(dates)}
    return {"alive": True, "latest_date": None}


def _reload_remote1() -> bool:
    raw = _engine_get("?cmd=reload&t=1", timeout=10.0)
    try:
        ack = json.loads(raw or b"")
    except (ValueError, UnicodeError):
        return False
    return (isinstance(ack, dict) and ack.get("ok") is True
            and str(ack.get("remote")) == "1")


def _dir_stats(path: Path) -> dict:
    if not path.exists():
        return {"exists": False, "files": 0, "size_gb": 0.0}
    total = 0
    count = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                if entry.is_file(follow_symlinks=False):
                    count += 1
                    total += entry.stat(follow_symlinks=False).st_size
    except OSError:
        pass
    return {"exists": True, "files": count, "size_gb": round(total / (1024 ** 3), 2)}


def _tail_file(path: Path, lines: int = 120) -> str:
    if not path.exists():
        return ""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            chunk = min(size, max(lines * 256, 32768))
            f.seek(max(0, size - chunk))
            data = f.read().decode("utf-8", "replace")
        rows = data.splitlines()
        return "\n".join(rows[-lines:])
    except OSError as exc:
        return f"读取日志失败: {exc}"


def run_sync(trigger: str = "manual") -> dict:
    """Run upstream updater safely, protecting data1/CURRENT against partial failure."""
    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "error": "同步任务正在运行中"}

    t0 = time.monotonic()
    _sync_state.update({
        "running": True,
        "started_at": _now_str(),
        "finished_at": None,
        "last_trigger": trigger,
    })

    had_backup = False
    before_current: str | None = None
    if CURRENT_FILE.exists():
        try:
            before_current = CURRENT_FILE.read_text(encoding="utf-8", errors="replace").strip()
            shutil.copy2(CURRENT_FILE, CURRENT_BAK_FILE)
            had_backup = True
        except OSError:
            had_backup = False

    _append_sync_log(f"=== 同步开始（{trigger}）===")
    success_marker = False
    fail_note: str | None = None

    def record_progress(line: str) -> None:
        nonlocal success_marker, fail_note
        # market_v3.sync_successes consumes this marker as a finality event.
        # The downloader only reports transfer completion, before engine reload.
        if re.fullmatch(r"(?:\[log\]\s*)?Success: 同步已 100% 完成[!！]?", line):
            success_marker = True
        if "对不齐" in line or "auth failed" in line.lower() or "授权失败" in line:
            fail_note = "下载校验或认证失败"
        _append_sync_log(line.replace("Success: 同步已", "下载进度：已"))

    try:
        if not UPDATER_BIN.exists():
            raise FileNotFoundError(f"未找到同步程序: {UPDATER_BIN}")

        proc = subprocess.Popen(
            [str(UPDATER_BIN)],
            cwd=str(VAR_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert proc.stdout is not None
        buf = bytearray()
        while True:
            ch = proc.stdout.read(1)
            if not ch:
                if buf:
                    line = buf.decode("utf-8", "replace").strip()
                    if line:
                        record_progress(line)
                break
            if ch in (b"\n", b"\r"):
                if buf:
                    line = buf.decode("utf-8", "replace").strip()
                    buf.clear()
                    if line:
                        record_progress(line)
            else:
                buf.extend(ch)
        rc = proc.wait()
        _append_sync_log(f"更新程序退出码: {rc}")

        if rc == 0 and success_marker:
            # A completed download with unverified visibility must not trigger
            # a CURRENT rollback. Preserve the files for diagnostics.
            reason = fail_note
            if not reason and not _reload_remote1():
                reason = "未收到 remote1 重载成功确认"
            if not reason:
                with _catalog_lock:
                    _catalog_cache.update(at=0.0, val=None)
                probe = _probe_engine_latest()
                latest = probe["latest_date"]
                if not probe["alive"]:
                    reason = "重载后引擎未响应或股票代码不可读"
                elif not latest:
                    reason = "重载后未读到最近四个月的日线"
                elif latest != datetime.now().strftime("%Y%m%d"):
                    reason = f"最新日线为 {latest}，未确认当日日线（可能休市或上游未更新）"
            if reason:
                note = f"下载完成，生效未验证：{reason}"
            else:
                note = f"Success: 同步已 100% 完成，remote1 重载及当日日线 {latest} 已验证"
            _append_sync_log(note)
            result = {"ok": not reason, "note": note}
        else:
            restored = False
            if (rc != 0 or fail_note) and had_backup and CURRENT_BAK_FILE.exists():
                after_current = CURRENT_FILE.read_text(encoding="utf-8", errors="replace").strip() if CURRENT_FILE.exists() else None
                if after_current != before_current and before_current:
                    # 旧清单也可能已被上游移除，切勿让 CURRENT 指向不存在的文件。
                    if (re.fullmatch(r"MANIFEST-\d+", before_current)
                            and (CURRENT_FILE.parent / before_current).is_file()):
                        shutil.copy2(CURRENT_BAK_FILE, CURRENT_FILE)
                        _reload_remote1()
                        restored = True
            reason = fail_note or f"未检测到 100% 完成标志（rc={rc}）"
            if restored:
                reason += f"；已自动回退 data1/CURRENT -> {before_current}"
            _append_sync_log(f"⚠️ 同步未生效：{reason}")
            result = {"ok": False, "note": reason}
    except Exception as exc:
        reason = f"同步执行异常: {exc}"
        _append_sync_log(f"❌ {reason}")
        result = {"ok": False, "note": reason}
    finally:
        dur = round(time.monotonic() - t0, 1)
        _append_sync_log(f"=== 同步结束（耗时 {dur}s）===")
        _sync_state.update({
            "running": False,
            "finished_at": _now_str(),
            "last_ok": result["ok"],
            "last_duration_sec": dur,
            "last_note": result["note"],
        })
        _sync_lock.release()
    return result


def _scheduler_loop() -> None:
    last_fired = ""
    if LAST_AUTO_FILE.exists():
        last_fired = LAST_AUTO_FILE.read_text(encoding="utf-8", errors="replace").strip()

    while not _stop_event.wait(20.0):
        sched = _read_schedule()
        if sched == "disabled":
            continue
        now = datetime.now()
        if now.weekday() >= 5:  # 周末跳过
            continue
        today = now.strftime("%Y-%m-%d")
        if last_fired == today:
            continue
        if now.strftime("%H:%M") == sched and not _sync_state["running"]:
            last_fired = today
            try:
                LAST_AUTO_FILE.write_text(today + "\n", encoding="utf-8")
            except OSError:
                pass
            threading.Thread(target=run_sync, args=("scheduled",), daemon=True).start()


def build_status() -> dict:
    probe = _probe_engine_latest()
    cur_manifest = None
    if CURRENT_FILE.exists():
        cur_manifest = CURRENT_FILE.read_text(encoding="utf-8", errors="replace").strip()
    return {
        "app": "Free-StockDB",
        "version": "0.9.9",
        "now": _now_str(),
        "engine": {
            "pid": _engine_pid_alive(),
            "port": ENGINE_PORT,
            "alive": probe["alive"],
            "latest_date": probe["latest_date"],
            "data1_current": cur_manifest,
        },
        "storage": {
            "var_dir": str(VAR_DIR),
            "data": _dir_stats(VAR_DIR / "data"),
            "data1": _dir_stats(VAR_DIR / "data1"),
            "mydb": _dir_stats(VAR_DIR / "mydb"),
        },
        "sync": {
            "urls": _read_sync_urls(),
            "schedule": _read_schedule(),
            "state": dict(_sync_state),
        },
        "has_viewer": (UI_DIR / "viewer.html").exists(),
    }


INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Free-StockDB 原生行情数据底座</title>
<style>
  :root {
    --bg:#0b1120; --bg-grad:radial-gradient(ellipse 80% 50% at 15% -10%, rgba(56,189,248,.14), transparent);
    --card:#131c31; --card-alt:#18233d; --line:#24324d; --line-hi:#33476b;
    --text:#e2e8f0; --muted:#94a3b8; --dim:#64748b;
    --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; --accent:#38bdf8; --btn:#2563eb; --btn-hi:#1d4ed8;
    --c6:#38bdf8; --c0:#34d399; --c3:#a78bfa; --c9:#fbbf24; --c5:#f472b6; --c1:#fb7185;
  }
  * { box-sizing:border-box; }
  body {
    margin:0; padding:24px 20px 40px; background:var(--bg-grad), var(--bg); color:var(--text);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
    font-variant-numeric:tabular-nums;
  }
  .wrap { max-width:1160px; margin:0 auto; }
  .top { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:14px; margin-bottom:20px; }
  .brand { display:flex; align-items:center; gap:12px; }
  .logo {
    width:40px; height:40px; border-radius:10px; background:linear-gradient(135deg,#1e3a8a,#0f172a);
    border:1px solid #33476b; display:flex; align-items:center; justify-content:center; flex-shrink:0;
  }
  h1 { margin:0; font-size:21px; font-weight:700; letter-spacing:-.2px; display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
  .ver { font-size:11px; font-weight:600; padding:2px 8px; border-radius:999px; background:rgba(56,189,248,.14); color:var(--accent); border:1px solid rgba(56,189,248,.28); }
  .sub { color:var(--muted); font-size:12.5px; margin-top:3px; }
  .row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  button, a.btn {
    background:var(--btn); color:#fff; border:1px solid transparent; border-radius:8px;
    padding:8px 14px; font-size:13px; font-weight:500; cursor:pointer; text-decoration:none; display:inline-flex; align-items:center; gap:6px;
    transition:background .15s, border-color .15s;
  }
  button:hover:not(:disabled), a.btn:hover { background:var(--btn-hi); }
  button:disabled { opacity:.55; cursor:not-allowed; }
  button.sec, a.sec { background:var(--card-alt); border-color:var(--line); color:var(--text); }
  button.sec:hover:not(:disabled), a.sec:hover { background:#1e2c4c; border-color:var(--line-hi); }
  button.sm { padding:4px 10px; font-size:12px; border-radius:6px; }

  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:14px; margin-bottom:18px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px 18px; }
  .k { color:var(--muted); font-size:12px; margin-bottom:8px; display:flex; justify-content:space-between; align-items:center; }
  .v { font-size:22px; font-weight:700; letter-spacing:-.3px; }
  .s { color:var(--muted); font-size:12px; margin-top:6px; word-break:break-all; line-height:1.45; }
  .badge { display:inline-flex; align-items:center; gap:5px; padding:2px 9px; border-radius:999px; font-size:12px; font-weight:600; }
  .dot { width:7px; height:7px; border-radius:50%; background:currentColor; }
  .ok { background:rgba(34,197,94,.15); color:var(--ok); }
  .err { background:rgba(239,68,68,.15); color:var(--err); }
  .warn { background:rgba(245,158,11,.15); color:var(--warn); }
  .tag { display:inline-block; padding:2px 7px; border-radius:6px; font-size:11px; background:#0f172a; border:1px solid var(--line); color:var(--muted); font-family:ui-monospace,SFMono-Regular,Consolas,monospace; }
  input { background:#0b1120; color:var(--text); border:1px solid var(--line); border-radius:8px; padding:6px 10px; font-size:13px; width:96px; }

  .segbar { height:7px; border-radius:999px; background:#0b1120; overflow:hidden; display:flex; margin-top:9px; border:1px solid var(--line); }
  .segbar > div { height:100%; transition:width .3s; }

  .sec-head { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:14px; }
  .sec-title { font-size:15px; font-weight:700; display:flex; align-items:center; gap:8px; }
  .inst-strip { background:#0d1526; border:1px solid var(--line); border-radius:10px; padding:12px 14px; margin-bottom:14px; }
  .inst-pills { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }
  .pill { display:inline-flex; align-items:center; gap:6px; padding:4px 10px; border-radius:8px; background:var(--card); border:1px solid var(--line); font-size:12px; }
  .swatch { width:8px; height:8px; border-radius:2px; }

  .tbl-wrap { overflow-x:auto; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th { text-align:left; color:var(--muted); font-weight:600; font-size:11.5px; text-transform:uppercase; letter-spacing:.3px; padding:9px 10px; border-bottom:1px solid var(--line); white-space:nowrap; }
  td { padding:11px 10px; border-bottom:1px solid rgba(36,50,77,.65); vertical-align:middle; }
  tr:last-child td { border-bottom:none; }
  tr:hover td { background:rgba(30,41,59,.35); }
  .ds-name { font-weight:600; color:var(--text); }
  .ds-sub { font-size:11.5px; color:var(--dim); margin-top:2px; font-family:ui-monospace,SFMono-Regular,Consolas,monospace; }
  .fields-col { color:var(--muted); font-size:12px; max-width:300px; line-height:1.45; }

  .preview-box { margin-top:12px; background:#070c17; border:1px solid var(--line-hi); border-radius:10px; padding:12px 14px; display:none; }
  .preview-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:8px; font-size:12px; color:var(--accent); }
  pre { background:#060a13; border:1px solid var(--line); border-radius:10px; padding:14px; font-size:12px; line-height:1.5; overflow:auto; max-height:360px; white-space:pre-wrap; word-break:break-all; margin:0; }
  .tabs { display:flex; gap:8px; margin-bottom:10px; flex-wrap:wrap; align-items:center; }
  .tabs button.active { background:var(--btn); border-color:transparent; }
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div class="brand">
      <div class="logo">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
          <rect x="3" y="12" width="4" height="8" rx="1" fill="#38bdf8"/>
          <rect x="10" y="7" width="4" height="13" rx="1" fill="#22c55e"/>
          <rect x="17" y="4" width="4" height="16" rx="1" fill="#f59e0b"/>
        </svg>
      </div>
      <div>
        <h1>Free-StockDB 原生行情数据底座 <span class="ver">v0.9.9</span></h1>
        <div class="sub">fnOS 原生静态引擎 · 引擎端口 7899 · 管理面板 7898</div>
      </div>
    </div>
    <div class="row">
      <button id="btnSync" onclick="triggerSync()">立即增量同步</button>
      <a id="btnViewer" class="btn sec" href="/viewer.html" target="_blank" style="display:none">行情数据看板</a>
      <button class="sec" onclick="refreshAll(true)">刷新</button>
    </div>
  </div>

  <div class="grid">
    <div class="card">
      <div class="k"><span>引擎状态 (:7899)</span><span id="engPid" class="tag">PID -</span></div>
      <div class="v" id="engState">检测中...</div>
      <div class="s" id="engMeta">-</div>
    </div>
    <div class="card">
      <div class="k"><span>最新 A 股日K日期</span><span class="tag">000001 探针</span></div>
      <div class="v" id="latestDate">-</div>
      <div class="s" id="curManifest">-</div>
    </div>
    <div class="card">
      <div class="k"><span>数据目录占用</span><span id="fileCountTag" class="tag">-</span></div>
      <div class="v" id="diskTotal">-</div>
      <div class="segbar" title="data 基础库 / data1 增量库 / mydb 私有库">
        <div id="barData" style="background:#38bdf8;width:0%"></div>
        <div id="barData1" style="background:#22c55e;width:0%"></div>
        <div id="barMydb" style="background:#f59e0b;width:0%"></div>
      </div>
      <div class="s" id="diskDetail">-</div>
    </div>
    <div class="card">
      <div class="k"><span>自动定时同步</span><span class="tag">交易日</span></div>
      <div class="row" style="margin-top:2px">
        <input id="schedInput" value="15:50" placeholder="15:50/disabled">
        <button class="sec sm" onclick="saveSchedule()">保存</button>
      </div>
      <div class="s" id="syncState">-</div>
    </div>
  </div>

  <div class="card" style="margin-bottom:18px">
    <div class="sec-head">
      <div class="sec-title">
        <span>原生数据资产目录</span>
        <span id="catBadge" class="badge ok" style="display:none">探测中</span>
      </div>
      <div class="row">
        <span class="s" id="catTime" style="margin-top:0">-</span>
        <button id="btnProbe" class="sec sm" onclick="refreshCatalog(true)">重新探测</button>
      </div>
    </div>

    <div class="inst-strip">
      <div class="row" style="justify-content:space-between">
        <span style="font-size:13px;font-weight:600">标的码表构成 <span id="instTotal" style="color:var(--accent)">-</span></span>
        <span class="s" id="instSplit" style="margin-top:0">-</span>
      </div>
      <div class="segbar" id="instBar" style="height:8px;margin-top:8px"></div>
      <div class="inst-pills" id="instPills"></div>
    </div>

    <div class="tbl-wrap">
      <table>
        <thead>
          <tr>
            <th>数据类型 / 键前缀</th>
            <th>状态</th>
            <th>时间覆盖 / 规模</th>
            <th>包含字段与说明</th>
            <th>存储库层</th>
            <th style="text-align:right">抽样</th>
          </tr>
        </thead>
        <tbody id="dsBody">
          <tr><td colspan="6" style="color:var(--muted);text-align:center;padding:22px">正在向 7899 引擎探测原生数据集...</td></tr>
        </tbody>
      </table>
    </div>

    <div id="previewBox" class="preview-box">
      <div class="preview-head">
        <span id="previewTitle">抽样预览</span>
        <button class="sec sm" onclick="document.getElementById('previewBox').style.display='none'">关闭</button>
      </div>
      <pre id="previewPre"></pre>
    </div>
  </div>

  <div class="card">
    <div class="tabs">
      <button id="tabSync" class="sec active" onclick="switchLog('sync')">同步日志 (sync.log)</button>
      <button id="tabEngine" class="sec" onclick="switchLog('engine')">引擎日志 (log.txt)</button>
      <button id="tabUi" class="sec" onclick="switchLog('ui')">面板日志 (ui.log)</button>
      <span class="s" id="urlInfo" style="margin-left:auto;margin-top:0"></span>
    </div>
    <pre id="logBox">加载中...</pre>
  </div>
</div>

<script>
let currentLog = 'sync';
let wasSyncRunning = false;
const BUCKET_COLORS = {'6':'var(--c6)','0':'var(--c0)','3':'var(--c3)','9':'var(--c9)','5':'var(--c5)','1':'var(--c1)'};

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function refreshStatus() {
  const r = await fetch('/api/status');
  const d = await r.json();
  document.getElementById('engState').innerHTML = d.engine.alive
    ? '<span class="badge ok"><span class="dot"></span>运行中</span>'
    : '<span class="badge err"><span class="dot"></span>未响应</span>';
  document.getElementById('engPid').textContent = 'PID ' + (d.engine.pid || '-');
  document.getElementById('engMeta').textContent = '数据目录: ' + d.storage.var_dir;
  document.getElementById('latestDate').textContent = d.engine.latest_date || '未知';
  document.getElementById('curManifest').textContent = 'data1: ' + (d.engine.data1_current || '-');

  const g0 = d.storage.data.size_gb, g1 = d.storage.data1.size_gb, g2 = d.storage.mydb.size_gb;
  const total = g0 + g1 + g2;
  document.getElementById('diskTotal').textContent = total.toFixed(2) + ' GB';
  document.getElementById('fileCountTag').textContent = (d.storage.data.files + d.storage.data1.files + d.storage.mydb.files) + ' 文件';
  if (total > 0) {
    document.getElementById('barData').style.width = (g0 / total * 100).toFixed(1) + '%';
    document.getElementById('barData1').style.width = (g1 / total * 100).toFixed(1) + '%';
    document.getElementById('barMydb').style.width = Math.max(g2 > 0 ? 1.5 : 0, g2 / total * 100).toFixed(1) + '%';
  }
  document.getElementById('diskDetail').textContent = `data ${g0}G (${d.storage.data.files}) · data1 ${g1}G (${d.storage.data1.files}) · mydb ${g2}G`;

  if (document.activeElement.id !== 'schedInput') {
    document.getElementById('schedInput').value = d.sync.schedule;
  }
  const st = d.sync.state;
  const running = !!st.running;
  document.getElementById('btnSync').disabled = running;
  document.getElementById('btnSync').textContent = running ? '同步运行中...' : '立即增量同步';
  document.getElementById('syncState').textContent = running
    ? '正在同步（开始于 ' + st.started_at + '）'
    : (st.last_note ? '[' + st.finished_at + '] ' + st.last_note : '每日交易日 ' + d.sync.schedule + ' 自动同步');
  document.getElementById('urlInfo').textContent = '源: ' + (d.sync.urls.join(' | ') || '未配置');
  if (d.has_viewer) document.getElementById('btnViewer').style.display = 'inline-flex';
  if (wasSyncRunning && !running) { refreshCatalog(true); }
  wasSyncRunning = running;
}

async function refreshCatalog(force = false) {
  const btn = document.getElementById('btnProbe');
  btn.disabled = true;
  try {
    const r = await fetch('/api/catalog' + (force ? '?refresh=1' : ''));
    const d = await r.json();
    const inst = d.instruments || {};
    const availCnt = (d.datasets || []).filter(x => x.available).length;
    const badge = document.getElementById('catBadge');
    badge.style.display = 'inline-flex';
    badge.textContent = `${availCnt} / ${(d.datasets || []).length} 类就绪`;
    document.getElementById('catTime').textContent = '探测时间: ' + (d.updated_at || '-');

    document.getElementById('instTotal').textContent = inst.total ? `${inst.total.toLocaleString()} 只` : '-';
    document.getElementById('instSplit').textContent = inst.total
      ? `A 股 ${(inst.a_share_total || 0).toLocaleString()} 只 · 场内 ETF / 基金 ${(inst.etf_fund_total || 0).toLocaleString()} 只`
      : '未获取到码表';

    const bar = document.getElementById('instBar');
    const pills = document.getElementById('instPills');
    bar.innerHTML = '';
    pills.innerHTML = '';
    const total = inst.total || 0;
    (inst.buckets || []).forEach(b => {
      const col = BUCKET_COLORS[b.prefix] || '#64748b';
      if (total > 0 && b.count > 0) {
        const seg = document.createElement('div');
        seg.style.width = (b.count / total * 100).toFixed(2) + '%';
        seg.style.background = col;
        seg.title = `${b.label}: ${b.count}`;
        bar.appendChild(seg);
      }
      const pill = document.createElement('div');
      pill.className = 'pill';
      pill.innerHTML = `<span class="swatch" style="background:${col}"></span><span>${esc(b.label)} <span class="ds-sub">(${esc(b.prefix)}*)</span></span><strong>${b.count.toLocaleString()}</strong>`;
      pills.appendChild(pill);
    });

    const tbody = document.getElementById('dsBody');
    tbody.innerHTML = (d.datasets || []).map(ds => {
      const stHtml = ds.available
        ? '<span class="badge ok">可用</span>'
        : '<span class="badge warn">无数据</span>';
      const btnHtml = ds.sample_query
        ? `<button class="sec sm" onclick="previewSample('${esc(ds.name)}','${esc(ds.sample_query)}')">抽样</button>`
        : '<span class="s">-</span>';
      return `<tr>
        <td><div class="ds-name">${esc(ds.name)}</div><div class="ds-sub">${esc(ds.prefix)}</div></td>
        <td>${stHtml}</td>
        <td><div>${esc(ds.coverage)}</div><div class="s" style="margin-top:2px">${esc(ds.scale)}</div></td>
        <td class="fields-col">${esc(ds.fields)}</td>
        <td><span class="tag">${esc(ds.tier)}</span></td>
        <td style="text-align:right">${btnHtml}</td>
      </tr>`;
    }).join('');
  } finally {
    btn.disabled = false;
  }
}

async function previewSample(name, query) {
  const box = document.getElementById('previewBox');
  const pre = document.getElementById('previewPre');
  document.getElementById('previewTitle').textContent = `抽样预览 · ${name} (/engine?${query})`;
  box.style.display = 'block';
  pre.textContent = '正在向 7899 引擎读取样本...';
  try {
    const r = await fetch('/engine?' + query + '&json=1');
    const data = await r.json();
    let shown = data;
    if (Array.isArray(data)) {
      shown = { total_rows: data.length, tail_2: data.slice(-2) };
    } else if (data && typeof data === 'object' && !Array.isArray(data)) {
      const summary = {};
      for (const [k, v] of Object.entries(data)) {
        summary[k] = Array.isArray(v) ? { count: v.length, sample: v.slice(0, 5) } : v;
      }
      shown = summary;
    }
    pre.textContent = JSON.stringify(shown, null, 2);
  } catch (e) {
    pre.textContent = '读取失败: ' + e;
  }
}

async function refreshLogs() {
  const r = await fetch('/api/logs?kind=' + currentLog + '&lines=140');
  const d = await r.json();
  const box = document.getElementById('logBox');
  box.textContent = d.content || '(暂无日志)';
  box.scrollTop = box.scrollHeight;
}

function switchLog(k) {
  currentLog = k;
  ['sync','engine','ui'].forEach(x => document.getElementById('tab' + x[0].toUpperCase() + x.slice(1)).classList.toggle('active', x === k));
  refreshLogs();
}

async function triggerSync() {
  const r = await fetch('/api/sync', { method: 'POST' });
  const d = await r.json();
  alert(d.msg || d.error || '已触发');
  refreshAll(false);
}

async function saveSchedule() {
  const val = document.getElementById('schedInput').value.trim();
  const r = await fetch('/api/schedule', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({schedule: val}) });
  const d = await r.json();
  alert(d.msg || d.error);
  refreshStatus();
}

async function refreshAll(withCatalog = false) {
  const tasks = [refreshStatus(), refreshLogs()];
  if (withCatalog) tasks.push(refreshCatalog(true));
  await Promise.all(tasks);
}

refreshStatus();
refreshLogs();
refreshCatalog(false);
setInterval(() => { refreshStatus(); refreshLogs(); }, 5000);
</script>
</body>
</html>
"""


_READONLY_ENGINE_CMDS = {"get", "vals", "keys", "scan", "rscan", "exists", "size", "k2"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, obj: dict) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif parsed.path == "/api/status":
            self._send_json(200, build_status())
        elif parsed.path == "/api/catalog":
            qs = urllib.parse.parse_qs(parsed.query)
            force = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            self._send_json(200, build_catalog(force=force))
        elif parsed.path == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            kind = qs.get("kind", ["sync"])[0]
            lines = max(10, min(int(qs.get("lines", ["120"])[0] or 120), 500))
            target = {"sync": SYNC_LOG, "engine": ENGINE_LOG, "ui": UI_LOG}.get(kind, SYNC_LOG)
            self._send_json(200, {"kind": kind, "content": _tail_file(target, lines)})
        elif parsed.path == "/engine":
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            cmd = (qs.get("cmd") or [""])[0].strip()
            if cmd not in _READONLY_ENGINE_CMDS:
                self._send_json(403, {"error": f"仅允许只读查询指令，拒绝 cmd={cmd!r}"})
                return
            fwd_q = parsed.query
            if "json=" not in qs and "json" not in qs:
                fwd_q = (fwd_q + "&json=1") if fwd_q else "json=1"
            raw = _engine_get("?" + fwd_q, timeout=15.0)
            if raw is None:
                self._send_json(502, {"error": "本地 stockdb 引擎无响应"})
            else:
                self._send(200, raw, "application/json; charset=utf-8")
        elif parsed.path == "/viewer.html":
            vp = UI_DIR / "viewer.html"
            if vp.exists():
                html = vp.read_text(encoding="utf-8", errors="replace")
                html = html.replace("http://127.0.0.1:7899/", "/engine")
                html = html.replace("127.0.0.1:7899/", "/engine")
                html = html.replace("接口：127.0.0.1:7899", "接口：NAS 原生引擎 :7899（同源代理）")
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._send(404, b"viewer.html not bundled", "text/plain; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if parsed.path == "/api/sync":
            if _sync_state["running"]:
                self._send_json(409, {"ok": False, "error": "同步已在运行中，请稍候"})
                return
            threading.Thread(target=run_sync, args=("manual",), daemon=True).start()
            self._send_json(200, {"ok": True, "msg": "已启动增量同步（后台运行中）"})
        elif parsed.path == "/api/schedule":
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
                norm = _write_schedule(str(body.get("schedule", "")))
                self._send_json(200, {"ok": True, "schedule": norm, "msg": f"定时同步已保存：{norm}"})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")


def main() -> int:
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    sched = threading.Thread(target=_scheduler_loop, daemon=True)
    sched.start()
    server = ThreadingHTTPServer(("0.0.0.0", UI_PORT), Handler)

    def _handle_sig(_signum, _frame):
        _stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        _stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
