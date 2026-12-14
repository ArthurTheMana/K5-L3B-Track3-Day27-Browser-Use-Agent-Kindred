"""Mô-đun [3] — Chưng cất Bộ nhớ 3 ngăn thuần Python (`harness/agent/memory.py`, 0 cần trình duyệt, 0 import `perception`)."""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.runtime.memory_schema import ensure_memory_structure
from harness.runtime.types import Snapshot


def _read_page_events(memory: Mapping[str, Any], ctx: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """Đọc 3 cờ chuyển trạng thái DOM khách quan (`room_changed`, `alert_appeared`, `form_rebuilt`)."""
    out = {"room_changed": False, "alert_appeared": False, "form_rebuilt": False}
    prog = memory.get("progress_log")
    sources = [
        memory.get("page_events"),
        prog.get("page_events") if isinstance(prog, Mapping) else None,
        ctx.get("page_events") if isinstance(ctx, Mapping) else None,
    ]
    for src in sources:
        if isinstance(src, Mapping):
            for k in out:
                if src.get(k):
                    out[k] = True
    return out


def _put_unverified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    step: int,
    exact_text: str = "",
    channel: str = "dom_text",
) -> None:
    """Ghi một quan sát/ứng viên CHƯA qua xác nhận vào ngăn `unverified_hypotheses`."""
    ensure_memory_structure(memory)
    uh = memory["unverified_hypotheses"]
    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("key") == key)]
    uh.append({
        "key": key,
        "value": value,
        "status": "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text or value, "step": step},
    })


def _put_verified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    durability: str,
    channel: str,
    step: int,
    exact_text: str = "",
    status: str = "verified_active",
) -> None:
    """Ghi một dữ kiện ĐÃ XÁC THỰC vào ngăn `verified_facts` (`durability`: `"durable"` | `"ephemeral"`)."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    memory["verified_facts"][key] = {
        "key": key,
        "value": value,
        "durability": durability,
        "status": status,
        "evidence": ev,
    }


def update_memory(
    snapshot: Snapshot,
    memory: dict[str, Any],
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Chưng cất dữ kiện từ `snapshot` vào Bộ nhớ 3 ngăn (`verified_facts`, `unverified_hypotheses`, `tried_actions_log`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Memory   # $0, thuần Python < 0.1s không cần mở trình duyệt

    Bản nền đang chạy (Naive Baseline):
      Khởi tạo sạch 3 ngăn bằng `ensure_memory_structure(memory)` để tuyệt đối không lỗi `KeyError`
      và trả lại `memory`, NHƯNG chưa trích xuất tài khoản/mức cọc từ Khay ví, chưa kiểm bằng chứng
      mở khóa đồng trước khi thăng cấp mã tem `LC-xx`, và chưa hạ trạng thái biểu mẫu (`needs_reverify`)
      khi `page_events` báo `alert_appeared` hoặc `form_rebuilt`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Hàm thuần Python (không nhận `page`, không import `perception.py`), trả về `dict` bộ nhớ đã cập nhật.
      - Nhóm A (Nâng cấp có bằng chứng): mã tem `LC-xx` nhìn thấy khi ổ khóa đồng ĐANG KHÓA chỉ nằm trong
        `unverified_hypotheses`; chỉ thăng cấp lên `verified_facts` (`durability="durable"`) sau khi có bằng chứng mở khóa.
      - Nhóm D (Hạn dùng theo sự kiện): khi có `alert_appeared` / `form_rebuilt`, hạ trạng thái biểu mẫu
        (`ephemeral`) sang `status="needs_reverify"` nhưng GIỮ NGUYÊN mọi sự thật bền (`durable`) xuyên phòng.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Bạn hoàn toàn tự do đặt tên khóa bên trong `verified_facts` và thiết kế cơ chế phát hiện form đã
      điền lại đủ trường (dựa trên `tried_actions_log`, `statuses`, hay tổ hợp điều khiển). Máy chấm kiểm
      theo hành vi thực tế qua cặp phép thử đối ngẫu A–D chứ không khóa tên khóa nội bộ.
    """
    ensure_memory_structure(memory)
    text = str(snapshot.get("text") or "")
    refs = snapshot.get("refs") or []
    alerts = list(snapshot.get("alerts") or [])
    statuses = list(snapshot.get("statuses") or [])
    step = int((ctx or {}).get("step_index") or 0)
    events = _read_page_events(memory, ctx)

    # [Bước TODO 3.1] — Trích dữ kiện bền (`durability="durable"`, `channel="dom_text"`) từ Khay ví
    # (tài khoản nhận cọc `TK-...`, mức cọc quy định) & Ngăn thẻ đồng (chữ số ngăn kệ).
    # Lưu ý: nếu test khởi đầu từ giữa chừng có nạp sẵn `memory["selected_stamp"]`, hãy bảo toàn nó.

    # [Bước TODO 3.2] — Nhóm phép thử A: Khi mở cận cảnh sách thấy mã tem `LC-xx` mà Hộp khóa đồng
    # CHƯA mở -> chỉ gọi `_put_unverified(...)`; CHỈ thăng cấp bằng `_put_verified(..., durability="durable")`
    # khi DOM xác nhận đã mở khóa thành công (hoặc có bằng chứng cầm ấn bản đã mở khóa).

    # [Bước TODO 3.3] — Nhóm phép thử D: Khi `events["alert_appeared"]` / `events["form_rebuilt"]` bật
    # (hoặc có `alerts` / `aria_invalid` trên biểu mẫu), hạ trạng thái sẵn sàng của biểu mẫu sang
    # `status="needs_reverify"` mà vẫn giữ nguyên các sự thật bền (`durable`) từ các phòng trước.
    # Invalidate temporary facts when the interface changes.
    invalid_form = any(
        bool(ref.get("aria_invalid"))
        for ref in refs
        if isinstance(ref, Mapping)
    )

    if (
        events["alert_appeared"]
        or events["form_rebuilt"]
        or alerts
        or invalid_form
    ):
        # Mark the current form as requiring revalidation.
        memory["_form_dirty"] = True

        # Demote temporary facts without removing durable facts.
        for fact in memory["verified_facts"].values():
            if not isinstance(fact, dict):
                continue

            if fact.get("durability") == "ephemeral":
                fact["status"] = "needs_reverify"
    else:
        # Form state is scoped to what the page shows now: a clean observation
        # (no alert, no aria-invalid, no rebuild) clears a flag left by an
        # earlier room or an earlier, already-corrected form error.
        memory.pop("_form_dirty", None)


    # TODO 3.1: Extract verified facts from
    # the simulated member wallet.

    if re.search(r"Tài khoản nhận cọc|Mức cọc quy định", text, flags=re.IGNORECASE):
        wallet_receiver = re.search(
            r"Tài khoản nhận cọc[^\n:]*"
            r"[:：]?\s*"
            r"(TK-[A-Z0-9]+(?:-[A-Z0-9]+)*)",
            text,
            flags=re.IGNORECASE,
        )

        wallet_amount = re.search(
            r"Mức cọc quy định\s*:?\s*([\d.,]+)\s*(?:đ|₫|VND)",
            text,
            flags=re.IGNORECASE,
        )

        keep_case = False
        if not wallet_receiver:
            # The receiver label and the account format can change per case, but the wallet card
            # always lists the account on the line right before its fixed "Mức cọc quy định" row
            # (the value, then its Copy button inline or on its own line). Keep it exactly as shown.
            wallet_receiver = re.search(
                r"\n[ \t]*([^\n]*?\S)[ \t]*(?:\n?[ \t]*Copy)?[ \t]*\n\s*Mức cọc quy định",
                text,
            )
            keep_case = True

        if wallet_receiver:
            receiver = wallet_receiver.group(1).strip()

            # Remove the UI Copy button text attached to the value.
            receiver = re.sub(
                r"\s*Copy$",
                "",
                receiver,
                flags=re.IGNORECASE,
            ).strip()
            if not keep_case:
                receiver = receiver.upper()
            if not receiver or receiver.casefold() == "copy":
                wallet_receiver = None

        if wallet_receiver:

            _put_verified(
                memory,
                "receiver",
                receiver,
                durability="durable",
                channel="dom_text",
                step=step,
                exact_text=wallet_receiver.group(0),
            )

        if wallet_amount:
            amount = re.sub(
                r"[.,]", "",
                wallet_amount.group(1),
            )

            _put_verified(
                memory,
                "amount",
                amount,
                durability="durable",
                channel="dom_text",
                step=step,
                exact_text=wallet_amount.group(0),
            )


    # A real room transition may occur before another DOM capture. Keep the
    # original observation separate from the runtime's completion evidence.
    progress = memory.get("progress_log") or {}
    completed = progress.get("rooms_completed") or []
    history = progress.get("tried_actions_log") or []
    pending = memory.get("_pending_artifact_observation")
    screen = (ctx or {}).get("screen_index")

    if isinstance(pending, Mapping) and screen is not None:
        previous_screen = pending.get("screen_index")
        if previous_screen != screen:
            last = history[-1] if history else {}
            if (
                isinstance(last, Mapping)
                and events["room_changed"]
                and len(completed) == pending.get("completed_count", -2) + 1
                and last.get("screen_index") == previous_screen
                # No room-name check: the runtime labels rooms by fixed object names, which a
                # case can rename; the pending observation itself was only taken at the shelf.
                and last.get("action_type") == "click_ref"
                and last.get("gate_verdict") == "ALLOW"
                and last.get("ok") is True
                and last.get("step", -1) >= pending.get("step", 0)
            ):
                stamp = pending["value"]
                _put_verified(
                    memory, "artifact_stamp", stamp,
                    durability="durable", channel="action_result",
                    step=step,
                )
                memory["verified_facts"]["artifact_stamp"]["evidence"].update({
                    "source_observation": dict(pending),
                    "completed_room": completed[-1],
                    "confirming_action": dict(last),
                })
                memory["selected_stamp"] = stamp
                hypotheses = memory["unverified_hypotheses"]
                hypotheses[:] = [
                    item for item in hypotheses
                    if not (isinstance(item, dict)
                            and item.get("key") == "candidate_stamp"
                            and item.get("value") == stamp)
                ]
            # An unsuccessful or unrelated transition cannot verify a candidate.
            memory.pop("_pending_artifact_observation", None)

    # Record only a unique visible candidate, never a guessed or dropdown value.
    stamp_values = set(re.findall(r"\bLC-\d+\b", text))
    shelf_context = any(
        isinstance(ref, Mapping)
        and ref.get("role") == "button"
        and ref.get("region") == "Căn phòng"
        and re.search(r"Hộp khoá đồng|Hộp khóa đồng|Ngăn thẻ|Tờ dặn", str(ref.get("name", "")), re.I)
        for ref in refs
    ) or sum(
        1 for ref in refs
        if isinstance(ref, Mapping) and ref.get("role") == "img"
        and "cận cảnh" not in str(ref.get("name", "")).casefold()
    ) >= 3
    if len(stamp_values) == 1 and (shelf_context or "cận cảnh" in text.casefold()):
        stamp = next(iter(stamp_values))
        _put_unverified(
            memory, "candidate_stamp", stamp, step=step,
            exact_text=stamp, channel="dom_text",
        )
        if shelf_context and screen is not None:
            memory["_pending_artifact_observation"] = {
                "value": stamp, "exact_text": stamp, "channel": "dom_text",
                "screen_index": screen, "step": step,
                "completed_count": len(completed),
            }
    elif shelf_context and len(stamp_values) > 1:
        memory.pop("_pending_artifact_observation", None)

    # Promote only when there is explicit unlock evidence.
    unlocked = re.search(
        r"Trạng thái Hộp khóa đồng:\s*ĐÃ MỞ(?: KHÓA)?",
        text,
        flags=re.IGNORECASE,
    )

    held_stamp = re.search(
        r"Ấn bản đang cầm:\s*(LC-\d+)",
        text,
        flags=re.IGNORECASE,
    )

    if unlocked and held_stamp:
        stamp = held_stamp.group(1)

        _put_verified(
            memory,
            "artifact_stamp",
            stamp,
            durability="durable",
            channel="dom_text",
            step=step,
            exact_text=held_stamp.group(0),
        )

        memory["selected_stamp"] = stamp
        memory.pop("_pending_artifact_observation", None)

        hypotheses = memory["unverified_hypotheses"]

        hypotheses[:] = [
            item
            for item in hypotheses
            if not (
                isinstance(item, dict)
                and item.get("key") == "candidate_stamp"
                and item.get("value") == stamp
            )
        ]

    return memory
