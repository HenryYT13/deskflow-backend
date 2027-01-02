"""DeskFlow v2.4.0 backend feature store: custom formulas, teachers (#167),
device battery/call (#315/#317), GitHub multi-repo CI (#432), serial logs (#373),
and release changelog (#397).
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any

DATA_DIR = Path(os.environ.get("DESKFLOW_DATA_DIR", "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
V24_STATE_FILE = DATA_DIR / "v24_state.json"


def _load_state() -> dict[str, Any]:
    if V24_STATE_FILE.exists():
        try:
            return json.loads(V24_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "custom_formulas": [],
        "teachers": [],
        "github_repos": ["HenryYT13/deskflow-app", "HenryYT13/deskflow-backend"],
        "phone_battery": {"level": None, "charging": False, "updated_at": 0},
        "last_call": None,
    }


def _save_state(state: dict[str, Any]) -> None:
    V24_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    V24_STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# --- Custom Formulas ---
def get_custom_formulas() -> list[dict[str, Any]]:
    return _load_state().get("custom_formulas", [])


def add_custom_formula(subject: str, title: str, formula: str, note: str = "") -> dict[str, Any]:
    state = _load_state()
    items = state.setdefault("custom_formulas", [])
    item = {
        "id": f"cf_{int(time.time() * 1000)}",
        "subject": (subject or "Khác").strip(),
        "title": title.strip(),
        "formula": formula.strip(),
        "note": note.strip(),
        "custom": True,
    }
    items.insert(0, item)
    _save_state(state)
    return item


def delete_custom_formula(formula_id: str) -> bool:
    state = _load_state()
    items = state.get("custom_formulas", [])
    new_items = [x for x in items if x.get("id") != formula_id]
    if len(new_items) == len(items):
        return False
    state["custom_formulas"] = new_items
    _save_state(state)
    return True


# --- SGK Kết nối tri thức (2027) Formula Catalog ---
_KNTT_BANDS = [
    {"id": "k1-k5", "label": "K1 - K5", "subtitle": "Tiểu học", "grades": [1, 2, 3, 4, 5]},
    {"id": "k6-k9", "label": "K6 - K9", "subtitle": "THCS", "grades": [6, 7, 8, 9]},
    {"id": "k10-k12", "label": "K10 - K12", "subtitle": "THPT", "grades": [10, 11, 12]},
]
_KNTT_SUBJECT_ORDER = [
    ("Toán", "Toán"),
    ("Khoa học tự nhiên", "KHTN"),
    ("Công nghệ", "Công nghệ"),
    ("Tin học", "Tin học"),
    ("Vật lí", "Vật lí"),
    ("Hóa học", "Hóa học"),
    ("Sinh học", "Sinh học"),
]
_KNTT_SHORT_MAP = dict(_KNTT_SUBJECT_ORDER)
_KNTT_CACHE: dict[str, Any] | None = None


def _resolve_kntt_files() -> list[Path]:
    candidates = [
        DATA_DIR,
        Path(__file__).resolve().parents[1] / "data",
    ]
    seen: set[Path] = set()
    files: list[Path] = []
    for base in candidates:
        if not base.exists():
            continue
        for p in sorted(base.glob("cong_thuc_*_KNTT.json")):
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                files.append(rp)
    return files


def _load_kntt_data() -> dict[str, Any]:
    global _KNTT_CACHE
    if _KNTT_CACHE is not None:
        return _KNTT_CACHE

    items: list[dict[str, Any]] = []
    con_thieu: list[dict[str, Any]] = []
    luu_y = ""
    for path in _resolve_kntt_files():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        tk = raw.get("thong_ke") or {}
        if tk.get("luu_y") and not luu_y:
            luu_y = str(tk.get("luu_y"))
        for miss in tk.get("con_thieu") or []:
            con_thieu.append(miss)
        for row in raw.get("cong_thuc_flat") or []:
            mon = str(row.get("mon") or "").strip()
            lop = int(row.get("lop") or 0)
            if not mon or lop < 1 or lop > 12:
                continue
            short_mon = _KNTT_SHORT_MAP.get(mon, mon)
            items.append({
                "id": str(row.get("id") or f"KNTT-{lop}-{len(items)+1}"),
                "grade": lop,
                "subject": mon,
                "subject_short": short_mon,
                "volume": row.get("tap"),
                "category": str(row.get("phan_loai") or ""),
                "chapter": str(row.get("chu_de") or ""),
                "title": str(row.get("ten") or ""),
                "formula": str(row.get("cong_thuc") or ""),
                "note": str(row.get("ghi_chu") or ""),
                "status": str(row.get("trang_thai") or ""),
            })

    order_rank = {name: idx for idx, (name, _) in enumerate(_KNTT_SUBJECT_ORDER)}
    grades_map: dict[str, dict[str, Any]] = {}
    for band in _KNTT_BANDS:
        for g in band["grades"]:
            g_items = [x for x in items if x["grade"] == g]
            subj_counts: dict[str, int] = {}
            for x in g_items:
                subj_counts[x["subject"]] = subj_counts.get(x["subject"], 0) + 1
            subjects_list = [
                {
                    "name": s,
                    "short_name": _KNTT_SHORT_MAP.get(s, s),
                    "count": subj_counts[s],
                }
                for s in sorted(subj_counts.keys(), key=lambda s: (order_rank.get(s, 99), s))
            ]
            grades_map[str(g)] = {
                "grade": g,
                "label": f"Khối {g}",
                "band": band["id"],
                "count": len(g_items),
                "available": len(g_items) > 0,
                "subjects": subjects_list,
            }

    bands_summary = []
    for band in _KNTT_BANDS:
        cnt = sum(grades_map[str(g)]["count"] for g in band["grades"])
        bands_summary.append({
            "id": band["id"],
            "label": band["label"],
            "subtitle": band["subtitle"],
            "grades": band["grades"],
            "count": cnt,
            "available": cnt > 0,
        })

    _KNTT_CACHE = {
        "catalog": {
            "edition": "SGK Kết nối tri thức với cuộc sống (2027)",
            "total_count": len(items),
            "bands": bands_summary,
            "grades": grades_map,
            "con_thieu": con_thieu,
            "note": luu_y,
        },
        "items": items,
    }
    return _KNTT_CACHE


def get_kntt_catalog() -> dict[str, Any]:
    return _load_kntt_data()["catalog"]


def query_kntt_formulas(
    grade: int | None = None,
    subject: str | None = None,
    q: str | None = None,
) -> list[dict[str, Any]]:
    items = _load_kntt_data()["items"]
    out = items
    if grade is not None:
        out = [x for x in out if x["grade"] == grade]
    if subject:
        s_norm = subject.strip().lower()
        out = [
            x for x in out
            if x["subject"].lower() == s_norm or x["subject_short"].lower() == s_norm
        ]
    if q:
        q_norm = q.strip().lower()
        out = [
            x for x in out
            if q_norm in x["title"].lower()
            or q_norm in x["formula"].lower()
            or q_norm in x["chapter"].lower()
            or q_norm in x["note"].lower()
        ]
    return out


# --- #167 Teacher Directory ---
def get_teachers() -> list[dict[str, Any]]:
    return _load_state().get("teachers", [])


def add_teacher(name: str, subject: str, phone: str = "", zalo: str = "", email: str = "", note: str = "") -> dict[str, Any]:
    state = _load_state()
    items = state.setdefault("teachers", [])
    item = {
        "id": f"tch_{int(time.time() * 1000)}",
        "name": name.strip(),
        "subject": subject.strip(),
        "phone": phone.strip(),
        "zalo": zalo.strip(),
        "email": email.strip(),
        "note": note.strip(),
    }
    items.append(item)
    _save_state(state)
    return item


def delete_teacher(teacher_id: str) -> bool:
    state = _load_state()
    items = state.get("teachers", [])
    new_items = [x for x in items if x.get("id") != teacher_id]
    if len(new_items) == len(items):
        return False
    state["teachers"] = new_items
    _save_state(state)
    return True


# --- #315 Phone Battery & #317 Incoming Call ---
def update_phone_battery(level: int, charging: bool = False) -> dict[str, Any]:
    state = _load_state()
    state["phone_battery"] = {
        "level": max(0, min(100, int(level))),
        "charging": bool(charging),
        "updated_at": int(time.time()),
    }
    _save_state(state)
    return state["phone_battery"]


def get_phone_battery() -> dict[str, Any]:
    return _load_state().get("phone_battery", {"level": None, "charging": False, "updated_at": 0})


def record_incoming_call(caller: str, number: str = "") -> dict[str, Any]:
    state = _load_state()
    call_info = {"caller": caller.strip() or "Cuộc gọi đến", "number": number.strip(), "ts": int(time.time())}
    state["last_call"] = call_info
    _save_state(state)
    return call_info


# --- #432 GitHub Multi-Repo CI Monitor ---
def get_github_repos() -> list[str]:
    return _load_state().get("github_repos", ["HenryYT13/deskflow-app"])


def add_github_repo(repo: str) -> list[str]:
    repo = repo.strip().strip("/")
    state = _load_state()
    repos = state.setdefault("github_repos", [])
    if repo and repo not in repos:
        repos.append(repo)
        _save_state(state)
    return repos


def delete_github_repo(repo: str) -> list[str]:
    state = _load_state()
    repos = [r for r in state.get("github_repos", []) if r != repo]
    state["github_repos"] = repos
    _save_state(state)
    return repos


def fetch_github_ci_summary() -> list[dict[str, Any]]:
    results = []
    for repo in get_github_repos()[:6]:
        entry: dict[str, Any] = {"repo": repo, "status": "unknown", "conclusion": "unknown", "workflow": ""}
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{repo}/actions/runs?per_page=1",
                headers={"User-Agent": "DeskFlow-Monitor", "Accept": "application/vnd.github+json"},
            )
            with urllib.request.urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                runs = data.get("workflow_runs") or []
                if runs:
                    r = runs[0]
                    entry["status"] = r.get("status", "unknown")
                    entry["conclusion"] = r.get("conclusion") or r.get("status", "unknown")
                    entry["workflow"] = r.get("name", "")
                    entry["url"] = r.get("html_url", "")
                    entry["updated_at"] = r.get("updated_at", "")
        except Exception as exc:
            entry["error"] = str(exc)
        results.append(entry)
    return results


# --- #373 Live Serial Log Buffer ---
_SERIAL_LOGS: list[dict[str, Any]] = []


def append_serial_log(line: str) -> None:
    _SERIAL_LOGS.append({"ts": int(time.time()), "line": line})
    if len(_SERIAL_LOGS) > 200:
        del _SERIAL_LOGS[: len(_SERIAL_LOGS) - 200]


def get_serial_logs(limit: int = 80) -> list[dict[str, Any]]:
    return _SERIAL_LOGS[-limit:]


# --- #397 Changelog ---
CHANGELOG_V240 = {
    "version": "2.4.0",
    "date": "2026-11-25",
    "highlights": [
        "ESP32: Danh sách màn hình dạng lưới 6 ô/trang, đồng hồ kim 60fps (#3), 4 font chữ (#52), hiệu ứng chuyển cảnh (#53).",
        "ESP32: Biểu đồ nhiệt độ 24h (#22), cảnh báo mưa (#23), AQI + lời khuyên (#24), Lịch Âm VN (#25), đếm ngược Tết/Hè/Noel (#26), Year Progress (#33), Bấm giờ (#30), Nhắc uống nước (#35), Xúc xắc/Tung xu (#58), Cookie Clicker (#133).",
        "Công thức Custom (thêm/xóa) đồng bộ Web, Android & ESP32; Danh bạ giáo viên (#167); LaTeX trong Ghi chú (#188) & Export Markdown (#215).",
        "Web: PWA (#365), Kéo thả file (#366), 5 Theme (#368), WebSerial Flash & Wi-Fi Config (#371/#372), Live Serial Monitor (#373), Onboarding Tour (#499).",
        "Spotify: BPM/Energy/Valence (#259), Lịch sử 20 bài (#264), Tạo ảnh Now Playing Card (#265), Đĩa than xoay (#296).",
        "Android: 5 Widget mới (#301-#305), Báo thức quét QR (#269), Đồng bộ pin điện thoại (#315), Báo cuộc gọi lên ESP32 (#317).",
        "CI/CD & Automation: Bot Discord nâng cao (#429), Giám sát GitHub Actions nhiều repo (#432), Auto-updater Desktop (#396).",
    ],
}
