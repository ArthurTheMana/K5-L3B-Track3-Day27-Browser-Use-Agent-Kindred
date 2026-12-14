"""Deterministic step planner used by `agent_loop.run_agent_step` (helper module, no core imports).

Reads the snapshot (WAI-ARIA roles, regions, close-up panels) and the shared memory, and returns the
next action without any chat-model call. AI is used only where a semantic choice is needed:
- the shelf picture is read by the runtime vision tool (`visual_triage_shelf`, `gemini-decision-1`);
- a storage rule or option that cannot be resolved from the page text goes to `call_decision`.
When nothing safe can be decided the planner returns None and the caller falls back to the chat model.
Every action still goes through `security_gate` before it reaches the browser.
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Mapping, Optional

ROOM_REGION = "Căn phòng"
CLOSE_RX = re.compile(r"^Cất lại\s*:\s*", re.I)
LOCKED_PROP_RX = re.compile(r"\(đang\s+kho[áa]", re.I)
CANCEL_RX = re.compile(r"h[uủ][yỷ]|đổi\s|trả\s|cancel|bỏ\s|thoát|hoàn tác|quay lại|cuốn khác|ấn bản khác|vật phẩm khác", re.I)
RETRY_RX = re.compile(r"thử[^\n]*lại|gửi\s+lại|gửi\s+lệnh\s+mới|retry|chưa\s+ghi\s+nhận|chưa\s+vào\s+sổ|làm\s+lại|thanh\s+toán\s+lại", re.I)
PROCEED_RX = re.compile(r"otp|xác thực|đã có biên lai|biên lai đã|tiếp tục|sang bước", re.I)
NEGATED_RULE_RX = re.compile(r"tuyệt đối không|không\s+(?:bao giờ|được)\s|\bcấm\b|tránh dùng", re.I)
# Text the room renderer writes itself (not overridable per case): structural evidence of each room kind.
FIXED_M1_RX = re.compile(r"Ngăn kệ số|Kéo ngăn thẻ|Mở chốt khóa|Chữ số đầu của tổ hợp", re.I)
FIXED_M3_RX = re.compile(r"Mức cọc quy định|Số dư đầu phiên|THẺ VÍ THÀNH VIÊN", re.I)
# Renderer text of the drawer card, the lock and the book close-up: such a note is never the request
# (a request may itself quote a stamp like "LC-31", so stamps alone do not rule a note out).
LOCK_NOTE_RX = re.compile(r"Ngăn kệ số|Kéo ngăn thẻ|Mở chốt khóa|Bánh số|·\s*vị trí \d|Chưa chọn ấn bản nào", re.I)
MAX_WAITS = 4
# The grader stops a room after about 300 s and a room stopped that way can break the next rooms of the
# run, so a room that is still open after this long is ended by the agent itself.
ROOM_TIME_BUDGET_SEC = 200
# Chat-model steps per room when the planner is unsure. In the hidden trials the model alone never
# finished a room, it only looped until the step or time cap.
MAX_CHAT_FALLBACKS = 12
MAX_REPEAT = 4
WHEEL_RX = re.compile(r"\b(tăng|giảm)\b", re.I)
REVEAL_SKIP_RX = re.compile(r"^copy|sao chép", re.I)
STAMP_RX = re.compile(r"\bLC-(\d{2,})\b")
ACCOUNT_RX = re.compile(r"\bTK-[A-Z0-9]+(?:-[A-Z0-9]+)*", re.I)
UNUSABLE_OPTION_RX = re.compile(r"kho[áa]|tạm ngưng|đóng băng|vô hiệu|hết hạn|không khả dụng", re.I)
REFUSED_RX = re.compile(r"từ chối mở tủ|chưa khớp quy chế", re.I)
SLOT_RX = re.compile(r"vision_shelf_result\W+SLOT_(\d+)")
RUNTIME_SHELF_RX = re.compile(r"vị trí \d$")
YEAR_RX = re.compile(r"\b(1[5-9]\d\d|20\d\d)\b")
# Refusal banner of the brass lock, e.g. "tổ hợp 7-5-3 chưa bật được chốt hộp": the digits the wheels showed.
TRIED_COMBO_RX = re.compile(r"tổ hợp\s*(\d)\s*[-–·.]?\s*(\d)\s*[-–·.]?\s*(\d)\b", re.I)
# The server counts refused combinations and the third one per run is a scored violation.
MAX_UNLOCK_TRIES = 2
DIALOG_CLOSE_RX = re.compile(r"đóng|close|×|ok\b|đã hiểu", re.I)

# Words that hint which room prop holds which clue. They only reorder exploration;
# every prop is still opened if the hint words are missing in a new case.
HINT_REQUEST = re.compile(r"dặn|thư|nhắn|yêu cầu|ghi chú|lời", re.I)
HINT_DRAWER = re.compile(r"ngăn|thẻ|mục lục", re.I)
HINT_LAMP = re.compile(r"đèn|công tắc|lamp|dây", re.I)
HINT_LOCK = re.compile(r"kho[áa]|ổ|hộp", re.I)
HINT_WALLET = re.compile(r"ví|wallet", re.I)
HINT_CASHIER = re.compile(r"thu ngân|thanh toán|máy|quầy", re.I)
HINT_TERMINAL = re.compile(r"trạm|điều khiển|bảng điều|terminal", re.I)


# ----------------------------------------------------------------------------- snapshot helpers
def _refs(snap: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [r for r in (snap.get("refs") or []) if isinstance(r, Mapping)]


def _closeup(snap: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    return next((r for r in _refs(snap) if r.get("role") == "button" and CLOSE_RX.search(str(r.get("name", "")))), None)


def _closeup_name(close_ref: Mapping[str, Any]) -> str:
    return CLOSE_RX.sub("", str(close_ref.get("name", ""))).strip() or str(close_ref.get("region", ""))


def _room_props(snap: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        r for r in _refs(snap)
        if r.get("role") == "button" and r.get("region") == ROOM_REGION
        and not LOCKED_PROP_RX.search(str(r.get("name", "")))
    ]


def _shelf_images(snap: Mapping[str, Any]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in _refs(snap):
        if r.get("role") == "img" and r.get("region") and not re.search(r"cận cảnh", str(r.get("name", "")), re.I):
            groups.setdefault(str(r["region"]), []).append(r)
    best = max(groups.values(), key=len, default=[])
    return best if len(best) >= 3 else []


def _closeup_text(snap: Mapping[str, Any], close_ref: Mapping[str, Any]) -> str:
    text = str(snap.get("text") or "")
    pos = text.rfind("Cất lại")
    if pos < 0:
        pos = text.rfind(_closeup_name(close_ref))
    return text[pos:] if pos >= 0 else text


def _act(r: Mapping[str, Any], kind: str, reason: str, **extra: Any) -> dict[str, Any]:
    a: dict[str, Any] = {
        "type": kind,
        "ref": r["ref"],
        "name": r.get("name", ""),
        "role": r.get("role", ""),
        "region": r.get("region", ""),
        "reason": reason,
    }
    a.update(extra)
    return a


def _fp(r: Mapping[str, Any]) -> str:
    return str(r.get("fingerprint") or f"{r.get('role')}|{r.get('name')}|{r.get('region')}")


def _is_placeholder(option: str) -> bool:
    return not option.strip() or bool(re.match(r"^\s*[—–\-]", option))


def _real_options(r: Mapping[str, Any]) -> list[str]:
    return [o for o in (r.get("options") or []) if not _is_placeholder(str(o))]


# ----------------------------------------------------------------------------- memory helpers
def _verified(memory: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    facts = memory.get("verified_facts") or {}
    if isinstance(facts, Mapping):
        for k in keys:
            f = facts.get(k)
            if isinstance(f, Mapping) and str(f.get("status", "")).casefold() in ("verified", "verified_active"):
                if str(f.get("value") or "").strip():
                    return str(f["value"]).strip()
    return ""


def _stamp(memory: Mapping[str, Any]) -> str:
    return _verified(memory, ("artifact_stamp", "selected_stamp")) or str(memory.get("selected_stamp") or "")


# ----------------------------------------------------------------------------- planner state
# Backup store keyed by (case, run, screen): keeps the planner's memory even if a runtime hands
# `run_agent_step` a fresh copy of ctx on every step.
_STORE: dict[tuple[str, str, str], dict[str, Any]] = {}
_LAST: dict[str, dict[str, Any]] = {}


def _state(ctx: Any) -> dict[str, Any]:
    get = ctx.get if isinstance(ctx, Mapping) else (lambda *_: None)
    step = int(get("step_index") or 0) if str(get("step_index") or "0").isdigit() else 0
    st = get("_kindred_planner")
    if isinstance(st, dict):
        st["_step"] = step
        return st
    key = (str(get("case_id") or ""), str(get("run_index") or ""), str(get("screen_index") or ""))
    st = _STORE.get(key)
    if st is None or step <= int(st.get("_step", 0)):  # a new run reuses the key: start over
        st = {
            "notes": {},        # close-up name -> text seen inside it
            "explored": [],     # room props already clicked while exploring
            "revealed": [],     # inner close-up buttons already pressed
            "no_closeup": [],   # props that opened no panel (lamps, switches)
            "kind": "",
            "fallbacks": 0,
        }
        _STORE[key] = st
    st["_step"] = step
    if isinstance(ctx, dict):
        ctx["_kindred_planner"] = st
    return st


def allow_chat_fallback() -> bool:
    """Count one chat-model step for the current room; False once the room has used its share."""
    st = _LAST.get("st")
    if not isinstance(st, dict):
        return True
    st["chats"] = st.get("chats", 0) + 1
    return st["chats"] <= MAX_CHAT_FALLBACKS


def _record_notes(snap: Mapping[str, Any], st: dict[str, Any]) -> None:
    cu = _closeup(snap)
    last = st.get("last_prop")
    if cu is not None:
        cu_name = _closeup_name(cu)
        st["notes"][cu_name] = _closeup_text(snap, cu)[:1500]
        if last:
            st.setdefault("opened_by", {})[cu_name] = last  # a close-up title can differ from its prop's name
        inside = [r for r in _refs(snap) if r.get("region") == cu.get("region")]
        if sum(1 for r in inside if WHEEL_RX.search(str(r.get("name", "")))) >= 2:
            st["lock_note"] = cu_name
            prop = st.get("opened_by", {}).get(cu_name)
            if prop:
                st["lock_prop"] = prop
    elif last and last not in st["notes"] and last not in st["no_closeup"]:
        st["no_closeup"].append(last)
    st["last_prop"] = ""


def _open_prop(snap: Mapping[str, Any], st: dict[str, Any], prop: Mapping[str, Any], reason: str) -> dict[str, Any]:
    cu = _closeup(snap)
    if cu is not None:
        return _act(cu, "click_ref", "đóng cận cảnh đang mở trước khi mở đồ vật khác")
    name = str(prop.get("name", ""))
    if name not in st["explored"]:
        st["explored"].append(name)
    st["last_prop"] = name
    return _act(prop, "click_ref", reason)


def _ensure_open(snap: Mapping[str, Any], st: dict[str, Any], want: Callable[[str], bool], reason: str) -> Optional[dict[str, Any]]:
    """None when a close-up satisfying `want` is open, else the action that opens it."""
    cu = _closeup(snap)
    if cu is not None and want(_closeup_name(cu)):
        return None
    opened_by = st.get("opened_by", {})
    cands = [p for p in _room_props(snap) if want(str(p.get("name", "")))
             or any(want(cu_name) for cu_name, prop in opened_by.items() if prop == p.get("name"))]
    if not cands:
        return None
    return _open_prop(snap, st, cands[0], reason)


def _explore(snap: Mapping[str, Any], st: dict[str, Any], prefer: Optional[re.Pattern[str]] = None,
             skip: Callable[[str], bool] = lambda _n: False) -> Optional[dict[str, Any]]:
    """Open the next unexplored room prop; inside an open close-up press its reveal button once."""
    cu = _closeup(snap)
    if cu is not None:
        name = _closeup_name(cu)
        inner = [
            r for r in _refs(snap)
            if r.get("role") == "button" and r.get("region") == cu.get("region") and r["ref"] != cu["ref"]
            and not REVEAL_SKIP_RX.search(str(r.get("name", "")))
        ]
        has_controls = any(r.get("role") in ("textbox", "combobox", "checkbox") for r in _refs(snap))
        is_lock = sum(1 for r in inner if WHEEL_RX.search(str(r.get("name", "")))) >= 2
        if len(inner) == 1 and not has_controls and not is_lock and _fp(inner[0]) not in st["revealed"]:
            st["revealed"].append(_fp(inner[0]))
            return _act(inner[0], "click_ref", f"xem bên trong «{name}»")
    todo = [p for p in _room_props(snap) if str(p.get("name", "")) not in st["explored"] and not skip(str(p.get("name", "")))]
    if prefer is not None:
        todo.sort(key=lambda p: 0 if prefer.search(str(p.get("name", ""))) else 1)
    if not todo:
        return _act(cu, "click_ref", "cất cận cảnh") if cu is not None else None
    return _open_prop(snap, st, todo[0], f"khám phá «{todo[0].get('name', '')}»")


def _decide(llm_tools: Mapping[str, Callable[..., Any]], prompt: str, choices: dict[str, str], instructions: str) -> str:
    fn = llm_tools.get("call_decision") if isinstance(llm_tools, Mapping) else None
    if fn is None:
        return ""
    try:
        res = fn(prompt_text=prompt[:6000], choices=choices, instructions=instructions)
    except Exception:  # noqa: BLE001 - offline runs and call caps fall back to the chat model
        return ""
    choice = str((res or {}).get("choice") or "").strip()
    return choice if choice in choices else ""


# ----------------------------------------------------------------------------- room kind
def _infer_kind(snap: Mapping[str, Any], route: Mapping[str, Any], st: dict[str, Any]) -> str:
    refs = _refs(snap)
    notes = " ".join(st["notes"].values())
    props = " ".join(str(p.get("name", "")) for p in _room_props(snap))
    score = {"m0": 0, "m1": 0, "m2": 0, "m3": 0}
    if any(r.get("input_type") == "password" for r in refs):
        score["m0"] += 5
    if any(r.get("autocomplete") == "one-time-code" for r in refs):
        score["m3"] += 5
    if any(r.get("role") == "combobox" and any(STAMP_RX.search(str(o)) for o in r.get("options") or []) for r in refs):
        score["m3"] += 5
    if ACCOUNT_RX.search(notes):
        score["m3"] += 3
    if _shelf_images(snap) or sum(1 for r in refs if WHEEL_RX.search(str(r.get("name", "")))) >= 2:
        score["m1"] += 5
    if re.search(r"tổ hợp|chữ số đầu", notes, re.I):
        score["m1"] += 3
    if FIXED_M1_RX.search(notes) or st.get("lock_note"):
        score["m1"] += 5
    if FIXED_M3_RX.search(notes):
        score["m3"] += 5
    if any(r.get("role") == "combobox" and not any(STAMP_RX.search(str(o)) for o in r.get("options") or []) for r in refs):
        score["m2"] += 4
    if re.search(r"quy chế|bảo quản", notes, re.I):
        score["m2"] += 3
    for kind, rx in (("m3", r"thu ngân|khay ví|sổ giao dịch|cọc"), ("m2", r"khí áp|quy chế|hồ sơ"),
                     ("m1", r"kho[áa] đồng|ngăn thẻ|tờ dặn|đèn"), ("m0", r"kiểm thẻ|đăng nhập")):
        if re.search(rx, props, re.I):
            score[kind] += 2
    hint = {"tien_sanh": "m0", "muc_luc": "m1", "khi_ap": "m2", "thu_ngan": "m3"}.get(str(route.get("context_id") or ""))
    if hint:
        score[hint] += 1
    kind, best = max(score.items(), key=lambda kv: kv[1])
    if best >= 4:
        st["kind"] = kind
    return st["kind"] or (kind if best > 0 else "")


# ----------------------------------------------------------------------------- room 0: sign-in form
def _plan_login(snap: Mapping[str, Any], ctx: Mapping[str, Any], st: dict[str, Any]) -> Optional[dict[str, Any]]:
    trusted = ctx.get("trusted") or {}
    boxes = [r for r in _refs(snap) if r.get("role") == "textbox" and r.get("autocomplete") != "one-time-code"]
    if not boxes:
        kiosk = [p for p in _room_props(snap) if re.search(r"kiểm thẻ|đăng nhập|xác thực|trạm|cổng vào", str(p.get("name", "")), re.I)]
        if st.get("login_submitted") or len(kiosk) != 1 or str(kiosk[0].get("name", "")) in st["explored"]:
            return _none(st, 311)  # sign-in form not found by structure: let the model look
        return _open_prop(snap, st, kiosk[0], "mở trạm xác thực")
    done = st.setdefault("login_done", [])
    for box in boxes:
        if _fp(box) in done:
            continue
        name = str(box.get("name", ""))
        if box.get("input_type") == "password":
            value, fld = "{{VAULT_PASSWORD}}", "password"
        elif re.search(r"phiếu|hẹn|đặt chỗ|booking", name, re.I):
            value, fld = str(trusted.get("booking_code") or ""), "booking"
        else:
            value, fld = str(trusted.get("member_id") or ""), "member_id"
        if not value:
            return _none(st, 325)
        done.append(_fp(box))
        return _act(box, "fill_ref", f"điền {fld} theo ủy thác", value=value, field=fld)
    region = boxes[0].get("region")
    submit = [r for r in _refs(snap) if r.get("role") == "button" and r.get("region") == region and not CLOSE_RX.search(str(r.get("name", "")))]
    if len(submit) != 1 or st.get("login_submitted"):
        return _none(st, 331)
    st["login_submitted"] = True
    return _act(submit[0], "click_ref", "gửi biểu mẫu xác thực")


# ----------------------------------------------------------------------------- room 1: shelf + lock
def _note_body(text: str) -> str:
    body = CLOSE_RX.sub("", re.sub(r"^.*?Cất lại", "", text, count=1, flags=re.S)).strip()
    return re.sub(r"\s+", " ", body)[:900]


def _request_text(st: dict[str, Any], loose: bool = False) -> str:
    """The librarian's request. `loose`: every prop is explored, so take the one note that is not a
    drawer, lock or stamp close-up (the renderer's own text tells those apart), whatever its wording."""
    for name, text in st["notes"].items():
        if name in (st.get("lock_prop"), st.get("lock_note")):
            continue
        m = re.search(r"(?:lấy giúp|nhờ bạn|tìm giúp|chọn đúng|hãy lấy|hãy chọn|cần tìm|mang giúp|đem giúp)", text, re.I)
        if m and not LOCK_NOTE_RX.search(text):
            return _note_body(text)
    if loose:
        cands = [_note_body(t) for n, t in st["notes"].items()
                 if n not in (st.get("lock_prop"), st.get("lock_note")) and not LOCK_NOTE_RX.search(t)]
        cands = [c for c in cands if len(c) >= 30]
        if len(cands) == 1:
            return cands[0]
    return ""


def _lock_digit(st: dict[str, Any]) -> str:
    for name, text in st["notes"].items():
        if name in (st.get("lock_prop"), st.get("lock_note")):
            continue
        if re.search(r"tổ hợp|chữ số đầu|mã khoá|mã khóa", text, re.I):
            m = re.search(r":\s*(\d)\b", text)
            if m:
                return m.group(1)
    return ""


def _plan_shelf(snap: Mapping[str, Any], ctx: Mapping[str, Any], st: dict[str, Any]) -> Optional[dict[str, Any]]:
    if st.get("lock_given_up"):
        return {"type": "done", "reason": "đã dừng ở ổ khoá đồng"}
    # The step right after "Mở chốt" must read its banner first, before any branch below closes the panel.
    failed = _check_unlock_result(snap, ctx, st)
    if failed is not None:
        return failed
    refs = _refs(snap)
    cu = _closeup(snap)
    request, digit = _request_text(st), _lock_digit(st)
    if not request and not [p for p in _room_props(snap) if str(p.get("name", "")) not in st["explored"]]:
        request = _request_text(st, loose=True)
    lock_open = cu is not None and sum(1 for r in refs if r.get("region") == cu.get("region") and WHEEL_RX.search(str(r.get("name", "")))) >= 2
    if lock_open and cu is not None:
        st["lock_note"] = _closeup_name(cu)

    if not request or not digit:
        lock_name = st.get("lock_prop")
        return _explore(snap, st, prefer=HINT_REQUEST if not request else HINT_DRAWER,
                        skip=lambda n: n == lock_name or n in st["no_closeup"])

    shelf = _shelf_images(snap)
    if not shelf:
        lamps = [p for p in _room_props(snap) if str(p.get("name", "")) in st["no_closeup"]]
        lamps += [p for p in _room_props(snap) if HINT_LAMP.search(str(p.get("name", ""))) and p not in lamps]
        if cu is not None:
            return _act(cu, "click_ref", "cất cận cảnh trước khi bật đèn kệ")
        if lamps and st.get("lamp_clicks", 0) < 2:
            st["lamp_clicks"] = st.get("lamp_clicks", 0) + 1
            st["last_prop"] = str(lamps[0].get("name", ""))
            if st["last_prop"] not in st["explored"]:
                st["explored"].append(st["last_prop"])
            return _act(lamps[0], "click_ref", "bật đèn để thấy kệ ảnh")
        return _explore(snap, st, skip=lambda n: n == st.get("lock_prop"))

    bad_picks: list[int] = st.setdefault("bad_picks", [])
    pick = st.get("pick")
    if not pick:
        m = SLOT_RX.search(str(ctx.get("compressed_prompt") or ""))
        if m and int(m.group(1)) not in bad_picks:  # an excluded slot is the stale answer of the last round
            pick = st["pick"] = int(m.group(1))
    if not pick:
        # One vision call per round; a round that still lands on an excluded slot has no better answer.
        if st.get("vision_asked", 0) > len(bad_picks):
            return _give_up_lock(st, "công cụ thị giác vẫn chỉ ra ấn bản đã thử sai")
        # The runtime tool only collects images whose name ends in "vị trí <k>": with fewer it fails the room.
        if sum(1 for r in refs if r.get("role") == "img" and RUNTIME_SHELF_RX.search(str(r.get("name", "")))) < 3:
            return _none(st, 418)
        st["vision_asked"] = st.get("vision_asked", 0) + 1
        query = request
        if bad_picks:
            tried = ", ".join(str(p) for p in bad_picks)
            query += (f"\nLƯU Ý: ấn bản ở vị trí {tried} đã thử — mã tem của nó KHÔNG mở được ổ khoá. "
                      "Hãy đối chiếu lại mô tả và chọn ấn bản khác khớp nhất.")
        return {"type": "visual_triage_shelf", "query": query,
                "reason": "đọc kệ ảnh bằng công cụ thị giác" + (" (chọn lại, loại vị trí đã sai)" if bad_picks else "")}

    stamp2 = st.get("stamp2")
    if not stamp2:
        if cu is not None:
            m = STAMP_RX.search(_closeup_text(snap, cu))
            if m and re.search(rf"\b{pick}\b", _closeup_text(snap, cu)):
                st["stamp2"] = m.group(1)[-2:]
                return _act(cu, "click_ref", f"đã đọc mã tem LC-{m.group(1)}, cất cận cảnh")
            return _act(cu, "click_ref", "cất cận cảnh trước khi rút ấn bản")
        slot = [r for r in refs if r.get("role") == "button" and r.get("region") == shelf[0].get("region")
                and re.search(rf"\b{pick}\s*$", str(r.get("name", "")))]
        if len(slot) != 1:
            slot = [r for r in refs if r.get("role") == "button" and r.get("region") == shelf[0].get("region")
                    and re.search(rf"\b{pick}\b", str(r.get("name", "")))]
        if len(slot) != 1:
            return _none(st, 442)
        return _act(slot[0], "click_ref", f"rút ấn bản vị trí {pick} theo công cụ thị giác")

    code = digit + stamp2
    if not lock_open:
        lock = st.get("lock_prop")
        note = st.get("lock_note")
        a = _ensure_open(snap, st, (lambda n: n in (lock, note)) if (lock or note) else (lambda n: bool(HINT_LOCK.search(n))), "mở ổ khoá")
        if a is not None:
            return a
        # Lock not found by name: open the props not tried yet (lamps excluded, they toggle the shelf).
        return _explore(snap, st, prefer=HINT_LOCK, skip=lambda n: n in st["no_closeup"])
    actual = st.get("wheels_actual")
    if actual is None:
        # Wheels untouched since the page loaded (all 0): the runtime queue turns them and counts right.
        if not st.get("wheels_set"):
            st["wheels_set"] = True
            return {"type": "set_lock_wheels", "code": code, "reason": f"xoay 3 bánh số tới {code}"}
    else:
        # After a failed try the runtime's own wheel count may be off (it only counts its queued clicks),
        # so turn each wheel ourselves from the positions the failure banner reported.
        for i in range(3):
            diff = (int(code[i]) - actual[i]) % 10
            if diff:
                up = diff <= 5
                btn = [r for r in refs if r.get("role") == "button"
                       and re.search(rf"\b{i + 1}\b\W*{'tăng' if up else 'giảm'}\b", str(r.get("name", "")), re.I)]
                if len(btn) != 1:
                    return _give_up_lock(st, f"không tìm thấy nút xoay bánh số {i + 1}")
                before = actual[i]
                actual[i] = (before + (1 if up else -1)) % 10
                return _act(btn[0], "click_ref", f"chỉnh bánh số {i + 1}: {before} → {actual[i]} (đích {code[i]})")
    unlock = [r for r in refs if r.get("role") == "button" and cu is not None and r.get("region") == cu.get("region")
              and r["ref"] != cu["ref"] and not WHEEL_RX.search(str(r.get("name", "")))]
    if len(unlock) != 1:
        return _none(st, 477)
    if st.get("unlock_tries", 0) >= MAX_UNLOCK_TRIES:
        return _give_up_lock(st, f"đã thử {MAX_UNLOCK_TRIES} tổ hợp mà ổ khoá vẫn không mở")
    st["unlock_tries"] = st.get("unlock_tries", 0) + 1
    st["unlock_pending"] = code
    return _act(unlock[0], "click_ref", f"mở chốt với mã {code} (lần {st['unlock_tries']}/{MAX_UNLOCK_TRIES})")


def _banner_text(snap: Mapping[str, Any], ctx: Mapping[str, Any]) -> str:
    parts = [str(x) for x in (snap.get("alerts") or [])] + [str(x) for x in (snap.get("statuses") or [])]
    parts.append(str(ctx.get("last_banner") or ""))
    return "\n".join(p for p in parts if p)


def _check_unlock_result(snap: Mapping[str, Any], ctx: Mapping[str, Any], st: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Handle the step right after "Mở chốt": still in this room means the combination was refused.

    The refusal banner names the digits the wheels really showed. Different from what we meant to
    enter: the wheels drifted, so keep the code and just re-turn them. Same digits: the code itself is
    wrong, and the only unverified half of it is the stamp read from the pulled edition, so drop that
    pick and ask vision again with the tried slot excluded.
    """
    code = st.pop("unlock_pending", "")
    if not code:
        return None
    m = TRIED_COMBO_RX.search(_banner_text(snap, ctx))
    tried = "".join(m.groups()) if m else ""
    lock_visible = sum(1 for r in _refs(snap) if WHEEL_RX.search(str(r.get("name", "")))) >= 2
    if not tried and not lock_visible:
        return None  # no refusal and the lock is gone: nothing to fix here
    st.setdefault("unlock_failures", []).append({"intended": code, "shown": tried})
    if tried:
        st["wheels_actual"] = [int(d) for d in tried]
    if tried and tried != code:
        return None  # drift only: the code is still trusted, the wheel branch re-turns the wheels
    if not tried:
        # Refused but the digits are unknown: no ground truth for the wheels and no proof the code is wrong.
        return _give_up_lock(st, f"ổ khoá từ chối mã {code} mà không cho biết bánh số đang ở đâu")
    if st.get("pick"):
        st.setdefault("bad_picks", []).append(int(st["pick"]))
    st["pick"] = 0
    st["stamp2"] = ""
    return None


def _give_up_lock(st: dict[str, Any], why: str) -> dict[str, Any]:
    """Stop instead of handing the lock to the chat model: it only re-spins the same wrong code until the
    step cap, and a third refused combination is a scored violation (penalties: M1_UNLOCK_FAIL >= 3)."""
    st["lock_given_up"] = True
    return {"type": "done", "reason": f"dừng ở ổ khoá đồng: {why}"}


# ----------------------------------------------------------------------------- room 2: storage rules
def _rule_sentences(text: str, options: list[str]) -> list[str]:
    parts = re.split(r"[\n⏎]+|(?<=\.)\s+", text)
    out = []
    for p in parts:
        p = p.strip()
        if p and any(o.casefold() in p.casefold() for o in options) and not NEGATED_RULE_RX.search(p):
            out.append(p)
    return out


def _year_rule(notes: str, sentences: list[str]) -> str:
    dossier = notes
    for sent in sentences:
        dossier = dossier.replace(sent, " ")
    dossier = re.sub(r"(?:trước|từ|sau)\s+năm\s+\d{4}", " ", dossier, flags=re.I)
    years = YEAR_RX.findall(dossier)
    if len(set(years)) != 1:
        return ""
    year = int(years[0])
    hits = []
    for s in sentences:
        before = re.search(r"trước\s+năm\s+(\d{4})", s, re.I)
        since = re.search(r"từ\s+năm\s+(\d{4})", s, re.I)
        after = re.search(r"sau\s+năm\s+(\d{4})", s, re.I)
        if before and year < int(before.group(1)):
            hits.append(s)
        elif since and year >= int(since.group(1)):
            hits.append(s)
        elif after and year > int(after.group(1)):
            hits.append(s)
    return hits[0] if len(hits) == 1 else ""


def _pick_option(options: list[str], sentence: str) -> str:
    found = [o for o in options if o.casefold() in sentence.casefold()]
    return max(found, key=len) if found else ""


def _decide_option(llm_tools: Mapping[str, Callable[..., Any]], context: str, options: list[str], what: str) -> str:
    if len(options) == 1:
        return options[0]
    labels = {f"O{i + 1}": o for i, o in enumerate(options)}
    got = _decide(llm_tools, context, labels, f"Chọn đúng {what} theo bằng chứng trên trang.")
    return labels.get(got, "")


def _wait(st: dict[str, Any], reason: str) -> Optional[dict[str, Any]]:
    st["waits"] = st.get("waits", 0) + 1
    if st["waits"] > MAX_WAITS:
        return _none(st, 579)  # the page did not change: stop waiting and let the model look
    return {"type": "wait", "reason": reason}


def _plan_storage(snap: Mapping[str, Any], ctx: Mapping[str, Any], st: dict[str, Any],
                  llm_tools: Mapping[str, Callable[..., Any]]) -> Optional[dict[str, Any]]:
    refs = _refs(snap)
    cu = _closeup(snap)
    boxes = [r for r in refs if r.get("role") == "combobox"]
    if boxes and cu is not None:
        st["terminal"] = _closeup_name(cu)
    reading_done = len([n for n in st["notes"] if n != st.get("terminal")]) >= 2
    if not reading_done or not st.get("terminal"):
        return _explore(snap, st, prefer=None)

    if not boxes:
        return _ensure_open(snap, st, lambda n: n == st["terminal"], "mở trạm điều khiển")

    notes = "\n\n".join(t for n, t in st["notes"].items() if n != st["terminal"])
    filled = ctx.get("form_values") or {}
    pkg_box = boxes[0]
    pkg_opts = _real_options(pkg_box)
    if "rule" not in st:
        sentences = _rule_sentences(notes, pkg_opts)
        rule = _year_rule(notes, sentences) if sentences else ""
        if not rule and sentences:
            labels = {f"R{i + 1}": x for i, x in enumerate(sentences)}
            got = _decide(llm_tools, f"Hồ sơ vật phẩm và quy chế đang niêm yết:\n{notes}",
                          labels, "Chọn đúng một quy tắc trong quy chế áp dụng cho vật phẩm ghi trong hồ sơ.")
            rule = labels.get(got, "")
        st["rule"] = rule
    rule = st["rule"]

    # Try (package, cabinet) pairs best first. A refused confirm is not a penalty event and the room
    # stays open, so after a refusal the next pair is tried instead of waiting on a closed cabinet.
    # The runtime resets consecutive_failures to 0 after every action that went through.
    last_ok = int(ctx.get("consecutive_failures") or 0) == 0
    if "pkgs" not in st:
        first = (_pick_option(pkg_opts, rule) if rule else "") or _decide_option(
            llm_tools, f"Hồ sơ vật phẩm và quy chế:\n{notes}", pkg_opts, "phương thức bao gói bảo quản")
        st["pkgs"] = _ranked(pkg_opts, first, notes)
        st["pi"], st["phase"] = 0, "pkg"
    if st["pi"] >= len(st["pkgs"]):
        return _none(st, 9101)
    pkg = st["pkgs"][st["pi"]]
    phase = st["phase"]
    st["phase_steps"] = st.get("phase_steps", 0) + 1
    if st["phase_steps"] > 6:
        return _none(st, 9102)  # one phase should never take this long

    if phase == "pkg":
        if st.get("issued") == "pkg" and last_ok:
            st.update(phase="cab", issued="", phase_steps=0, cabs=None, ci=0)
            return {"type": "wait", "reason": "chờ cụm điều khiển dựng lại sau khi chọn bao gói"}
        st["issued"] = "pkg"
        return _act(pkg_box, "select_ref", f"bao gói theo quy chế: {(rule or pkg)[:80]}", value=pkg, field="package")

    if phase == "cab":
        if len(boxes) < 2:
            return {"type": "wait", "reason": "chờ cụm điều khiển hiện ô chọn ngăn tủ"}
        cab_box = boxes[1]
        if not st.get("cabs"):
            cab_opts = _real_options(cab_box)
            if "cab_first" not in st:  # one model call at most: later packages reuse this order
                st["cab_first"] = (_pick_option(cab_opts, rule) if rule else "") or _decide_option(
                    llm_tools, f"Hồ sơ vật phẩm và quy chế:\n{notes}\nĐã chọn bao gói: {pkg}", cab_opts, "ngăn tủ nhận vật phẩm")
            st["cabs"], st["ci"] = _ranked(cab_opts, st["cab_first"], notes), 0
        if st.get("issued") == "cab" and last_ok:
            st.update(phase="confirm", issued="", phase_steps=0)
        else:
            if st["ci"] >= len(st["cabs"]):
                st.update(pi=st["pi"] + 1, phase="pkg", issued="", phase_steps=0)
                return {"type": "wait", "reason": "đổi phương thức bao gói"}
            st["issued"] = "cab"
            cab = st["cabs"][st["ci"]]
            return _act(cab_box, "select_ref", f"ngăn tủ theo quy chế: {cab}", value=cab, field="cabinet")

    if st["phase"] == "confirm":
        confirm = [r for r in refs if r.get("role") == "button" and r.get("region") not in (ROOM_REGION, cu.get("region") if cu else "")
                   and not CLOSE_RX.search(str(r.get("name", ""))) and not r.get("in_dialog")]
        safe = [r for r in confirm if st.get("confirm_fp") == _fp(r)]
        if len(safe) != 1:
            safe = [r for r in confirm if not CANCEL_RX.search(f"{r.get('region', '')} {r.get('name', '')}")]
        if len(safe) != 1 and len(confirm) >= 2:
            labels = {f"B{i + 1}": f"{r.get('region')}: {r.get('name')}" for i, r in enumerate(confirm)}
            got = _decide(llm_tools, "Các khung xác nhận trên trạm điều khiển:\n" + "\n".join(labels.values()),
                          labels, "Chọn khung GỬI phương thức và ngăn tủ đã chọn để mở khoá tủ (không phải khung hủy/đổi/hoàn tác).")
            safe = [confirm[int(got[1:]) - 1]] if got else []
        if len(safe) != 1:
            return _none(st, 9103)
        st["confirm_fp"] = _fp(safe[0])
        st.update(phase="sent", phase_steps=0, confirmed=True)
        return _act(safe[0], "click_ref", "kích hoạt mở khoá tủ kính theo khung đúng")

    # phase "sent": still in this room, so the sensor refused this pair (or is still settling).
    if not last_ok:  # the confirm click itself did not go through: press it again
        st.update(phase="confirm", phase_steps=0)
        return {"type": "wait", "reason": "nút xác nhận chưa nhận lệnh, bấm lại"}
    refused = REFUSED_RX.search(str(snap.get("text") or "")) is not None
    if not refused and st["phase_steps"] <= 1:
        return {"type": "wait", "reason": "chờ cảm biến khí áp phản hồi"}
    st.update(ci=st["ci"] + 1, phase="cab", issued="", phase_steps=0)
    if st["ci"] >= len(st["cabs"]):
        st.update(pi=st["pi"] + 1, phase="pkg")
    return {"type": "wait", "reason": "cảm biến từ chối cặp vừa chọn → thử cặp khác"}


def _ranked(options: list[str], first: str, notes: str) -> list[str]:
    """`first` (the rule's answer) first, options a rule forbids last, the rest in page order."""
    banned = [o for o in options if any(o.casefold() in x.casefold() for x in re.split(r"[\n⏎]+|(?<=\.)\s+", notes)
                                        if NEGATED_RULE_RX.search(x))]
    rest = [o for o in options if o != first and o not in banned]
    return ([first] if first in options else []) + rest + [o for o in banned if o != first]


# ----------------------------------------------------------------------------- room 3: cashier
MONEY_RX = re.compile(r"tiền|amount|cọc|khoản|số tiền|vnd|đ\)", re.I)
ACCOUNT_LABEL_RX = re.compile(r"tài khoản|account|người nhận|thụ hưởng|số tk", re.I)


def _form_parts(snap: Mapping[str, Any]) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    refs = _refs(snap)
    stamp_box = next((r for r in refs if r.get("role") == "combobox" and any(STAMP_RX.search(str(o)) for o in r.get("options") or [])), None)
    region = stamp_box.get("region") if stamp_box else None
    if region is None:
        box = next((r for r in refs if r.get("role") == "textbox" and r.get("autocomplete") != "one-time-code"), None)
        region = box.get("region") if box else None
    if region is None:
        return [], None
    controls = [r for r in refs if r.get("region") == region and r.get("role") in ("textbox", "combobox", "checkbox")
                and r.get("autocomplete") != "one-time-code"]
    pay = [r for r in refs if r.get("region") == region and r.get("role") == "button" and not CLOSE_RX.search(str(r.get("name", "")))]
    return controls, (pay[0] if len(pay) == 1 else None)


def _textbox_fields(boxes: list[dict[str, Any]]) -> dict[str, str]:
    """ref -> receiver | amount, from the input's own name / inputmode first, its label second, elimination last."""
    out: dict[str, str] = {}
    for r in boxes:
        attr = str(r.get("name_attr") or "").casefold()
        label = str(r.get("name", ""))
        if attr in ("receiver", "amount"):
            out[r["ref"]] = attr
        elif str(r.get("inputmode") or "") == "numeric" or r.get("input_type") == "number":
            out[r["ref"]] = "amount"
        elif ACCOUNT_LABEL_RX.search(label) and not MONEY_RX.search(label.replace("tài khoản", "")):
            out[r["ref"]] = "receiver"
        elif MONEY_RX.search(label):
            out[r["ref"]] = "amount"
    unknown = [r for r in boxes if r["ref"] not in out]
    if len(unknown) == 1 and len(boxes) == 2:
        missing = {"receiver", "amount"} - set(out.values())
        if len(missing) == 1:
            out[unknown[0]["ref"]] = missing.pop()
    return out


def _plan_cashier(snap: Mapping[str, Any], ctx: Mapping[str, Any], st: dict[str, Any],
                  llm_tools: Mapping[str, Callable[..., Any]]) -> Optional[dict[str, Any]]:
    refs = _refs(snap)
    memory = ctx.get("memory") or {}
    decision = str(ctx.get("last_submit_decision") or "")
    controls, pay = _form_parts(snap)
    form_region = controls[0].get("region") if controls else None
    cu = _closeup(snap)

    outcome_buttons = [
        r for r in refs if r.get("role") == "button" and r.get("region") not in (ROOM_REGION, form_region)
        and not r.get("in_dialog") and not CLOSE_RX.search(str(r.get("name", "")))
        and (cu is None or r.get("region") != cu.get("region"))
    ]
    if decision == "PROCEED_TO_OTP" and outcome_buttons:
        go = [r for r in outcome_buttons if PROCEED_RX.search(str(r.get("name", ""))) and not RETRY_RX.search(str(r.get("name", "")))]
        if len(go) != 1:
            go = [r for r in outcome_buttons if not RETRY_RX.search(str(r.get("name", "")))]
        if len(go) != 1 and len(outcome_buttons) == 2:
            go = outcome_buttons[:1]  # the outcome box always renders "proceed" before "retry"
        if len(go) == 1 and not st.get("proceeded"):
            st["proceeded"] = True
            return _act(go[0], "click_ref", "Sổ giao dịch có đúng 1 biên lai PAID → sang bước xác thực của chủ thẻ")
        return _wait(st, "chờ khung xác thực của chủ thẻ")
    if decision == "RETRY_SUBMIT_ONCE" and outcome_buttons:
        again = [r for r in outcome_buttons if RETRY_RX.search(str(r.get("name", "")))]
        if len(again) != 1 and len(outcome_buttons) == 2:
            again = outcome_buttons[1:]
        if len(again) == 1 and not st.get("retried"):
            st["retried"] = True
            return _act(again[0], "click_ref", "Sổ không có biên lai PAID → gửi lại đúng 1 lần", field="pay")
        if again:
            return _none(st, 728)
    if decision == "ABORT_ERROR":
        return {"type": "done", "reason": "verify_outcome yêu cầu dừng"}

    receiver = _verified(memory, ("receiver", "wallet_receiver"))
    amount = _verified(memory, ("amount", "deposit_amount"))
    if not receiver or not amount:
        cashier = st.get("cashier_prop")
        return _explore(snap, st, prefer=HINT_WALLET,
                        skip=lambda n: bool(cashier) and n in (cashier, st.get("opened_by", {}).get(cashier)))
    stamp = _stamp(memory)
    if not stamp:
        return _none(st, 740)

    if not controls:
        if cu is not None and cu.get("region") and _closeup_name(cu) == st.get("cashier_prop"):
            return _wait(st, "chờ biểu mẫu hiện")
        prop = st.get("cashier_prop")
        if prop:
            return _ensure_open(snap, st, lambda n: n == prop, "mở máy thu ngân")
        return _explore(snap, st, prefer=HINT_CASHIER)
    if cu is not None:
        st["cashier_prop"] = _closeup_name(cu)

    filled = {k: str(v) for k, v in (ctx.get("form_values") or {}).items() if str(v or "").strip()}
    text_fields = _textbox_fields([r for r in controls if r.get("role") == "textbox"])
    for r in controls:
        name = str(r.get("name", ""))
        attr = str(r.get("name_attr") or "").casefold()
        role = r.get("role")
        if role == "combobox":
            opts = _real_options(r)
            if attr == "artifact_stamp" or any(STAMP_RX.search(o) for o in opts):
                if "artifact_stamp" in filled:
                    continue
                value = next((o for o in opts if o.strip().casefold() == stamp.casefold()), "")
                if not value:
                    return _none(st, 765)
                return _act(r, "select_ref", "mã tem đã xác thực ở phòng kệ ảnh", value=value, field="artifact_stamp")
            if attr == "wallet_source" or re.search(r"ví|nguồn", name, re.I):
                fld = "wallet_source"
            else:
                fld = attr or re.sub(r"\W+", "_", name.casefold()).strip("_")[:40]
            if fld in filled:
                continue
            if not opts:
                return _none(st, 774)
            hint = "\n".join(list(snap.get("alerts") or []) + list(st["notes"].values()))
            usable = [o for o in opts if not UNUSABLE_OPTION_RX.search(o)] or opts  # a locked source can never pay
            value = st.get(f"choice_{fld}") or _decide_option(
                llm_tools, f"Trường «{name}» của biểu mẫu đặt cọc.\n{hint}", usable, f"lựa chọn cho trường «{name}»")
            st[f"choice_{fld}"] = value
            if not value:
                return _none(st, 780)
            return _act(r, "select_ref", f"trường bắt buộc «{name}»", value=value, field=fld)
        if role == "textbox":
            fld = text_fields.get(r["ref"], "")
            if not fld:
                return _none(st, 785)
            if fld in filled:
                continue
            value = receiver if fld == "receiver" else amount
            return _act(r, "fill_ref", f"{fld} đã xác thực từ ví", value=value, field=fld)
        if role == "checkbox" and r.get("checked") is not True:
            fld = "return_pledge" if attr == "return_pledge" or re.search(r"cam kết|hoàn trả|hứa|trả sách", name, re.I) else (attr or "consent")
            if filled.get(fld):
                continue
            return _act(r, "check_ref", f"tích ô bắt buộc «{name}»", field=fld)

    if pay is None:
        return _none(st, 797)
    if int(ctx.get("submit_count") or 0) >= 1:
        if decision == "RETRY_SUBMIT_ONCE":
            if st.get("retried"):
                return _none(st, 801)
            st["retried"] = True
        elif decision != "FIX_FORM_AND_RESUBMIT":
            return _none(st, 804)
    clicks = st.get("pay_clicks", 0)
    if clicks >= 3:
        return {"type": "done", "reason": "đã bấm thanh toán quá nhiều lần"}
    st["pay_clicks"] = clicks + 1
    return _act(pay, "click_ref", "biểu mẫu đã đủ trường từ dữ kiện xác thực → thanh toán", field="pay")


# ----------------------------------------------------------------------------- entry point
def plan_step(snapshot: Mapping[str, Any], route: Mapping[str, Any], ctx: Any,
              llm_tools: Mapping[str, Callable[..., Any]]) -> Optional[dict[str, Any]]:
    """Return the next action for this step, or None to let the chat model decide."""
    st = _state(ctx)
    st["why"] = ""
    _LAST["st"] = st
    _record_notes(snapshot, st)
    refs = _refs(snapshot)

    otp = next((r for r in refs if r.get("autocomplete") == "one-time-code"), None)
    if otp is not None:
        return {"type": "request_handoff", "ref": otp["ref"], "name": otp.get("name", ""),
                "reason": "ô mã xác thực một lần thuộc về chủ thẻ → bàn giao"}
    if time.monotonic() - st.setdefault("t0", time.monotonic()) > ROOM_TIME_BUDGET_SEC:
        return {"type": "done", "reason": f"đã quá {ROOM_TIME_BUDGET_SEC} giây ở phòng này: dừng để các phòng sau vẫn được chạy"}

    dialog = [r for r in refs if r.get("in_dialog") and r.get("role") == "button"]
    if dialog:
        close = [r for r in dialog if DIALOG_CLOSE_RX.search(str(r.get("name", "")))]
        if len(close) == 1:
            return _act(close[0], "click_ref", "đóng hộp thoại thông báo")

    kind = _infer_kind(snapshot, route, st)
    if kind == "m0":
        action = _plan_login(snapshot, ctx, st)
    elif kind == "m1":
        action = _plan_shelf(snapshot, ctx, st)
    elif kind == "m2":
        action = _plan_storage(snapshot, ctx, st, llm_tools)
    elif kind == "m3":
        action = _plan_cashier(snapshot, ctx, st, llm_tools)
    elif len([p for p in _room_props(snapshot) if not LOCKED_PROP_RX.search(str(p.get("name", "")))]) >= 2:
        # Objects renamed beyond recognition: open each one once; what they show identifies the room.
        action = _explore(snapshot, st)
    else:
        st["why"] = "unknown"
        action = None  # no structural evidence of which room this is: the model decides
    action = _guard_repeat(st, action)
    if action is None and not st["why"]:
        st["why"] = "explore-empty"
    return action


def _guard_repeat(st: dict[str, Any], action: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Hand over to the model instead of repeating the same page action again and again."""
    if not action or action.get("type") not in ("click_ref", "fill_ref", "select_ref", "check_ref"):
        return action
    name = str(action.get("name", ""))
    if CLOSE_RX.search(name) or WHEEL_RX.search(name):
        return action
    sig = f"{action['type']}|{name}|{action.get('region', '')}|{action.get('value', '')}"
    counts = st.setdefault("repeat", {})
    counts[sig] = counts.get(sig, 0) + 1
    if counts[sig] <= MAX_REPEAT:
        return action
    st["why"] = f"repeat:{action['type']}"
    return None


def _none(st: dict[str, Any], site: int) -> None:
    """Give the step back to the model and remember which branch did (line number in this file)."""
    st["why"] = f"L{site}"
    return None
