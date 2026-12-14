
"""Mô-đun [4] — Model Routing & Visual Decision."""

from __future__ import annotations

from harness.runtime.models_catalog import cheapest_chat_model
from harness.runtime.types import ModelRoute, Snapshot, StepContext


def select_model(
    snapshot: Snapshot,
    ctx: StepContext,
) -> ModelRoute:
    """Select a model and context from visible page evidence."""

    refs = snapshot.get("refs") or []

    visible_refs = [
        r for r in refs
        if float(r.get("opacity", 1.0)) >= 0.05
    ]

    img_refs = [
        r for r in visible_refs
        if r.get("role") == "img"
    ]

    has_alert = bool(snapshot.get("alerts"))

    has_otp_input = any(
        r.get("autocomplete") == "one-time-code"
        for r in visible_refs
    )

    failures = int(
        ctx.get("consecutive_failures") or 0
    )

    upgrade_requested = bool(
        ctx.get("weak_requested_upgrade")
    )

    labels = " ".join(
        [
            str(snapshot.get("text") or ""),
            *[
                f"{r.get('name', '')} "
                f"{r.get('region', '')}"
                for r in visible_refs
            ],
        ]
    ).casefold()

    # [Bước TODO 4.1] — Phát hiện kệ nhiều ảnh
    # thiếu mô tả chữ và bật visual decision.

    shelf_images = [
        r for r in img_refs
        if any(
            marker in (
                f"{r.get('name', '')} "
                f"{r.get('region', '')}"
            ).casefold()
            for marker in (
                "ấn bản",
                "trưng bày",
                "kệ ảnh",
            )
        )
    ]

    # A shelf is also recognised structurally (renamed objects in a new case):
    # three or more pictures sharing one region, outside a close-up panel.
    by_region: dict[str, int] = {}
    for r in img_refs:
        if "cận cảnh" not in str(r.get("name", "")).casefold():
            key = str(r.get("region") or "")
            by_region[key] = by_region.get(key, 0) + 1
    use_visual = len(shelf_images) >= 3 or max(by_region.values(), default=0) >= 3

    # [Bước TODO 4.2] — Chọn context_id
    # theo nhãn WAI-ARIA, không dùng screen_index.

    context_id = None

    if has_otp_input or any(
        marker in labels
        for marker in (
            "quầy thu ngân",
            "máy thu ngân",
            "khay ví thành viên",
            "biểu mẫu đặt cọc",
            "sổ giao dịch",
            "thanh toán cọc",
        )
    ):
        context_id = "thu_ngan"

    elif any(
        marker in labels
        for marker in (
            "khí áp",
            "phương thức bao gói",
            "quy chế bảo quản",
        )
    ):
        context_id = "khi_ap"

    elif use_visual or any(
        marker in labels
        for marker in (
            "phòng mục lục",
            "giá trưng bày",
            "hộp khóa đồng",
            "cận cảnh ấn bản",
        )
    ):
        context_id = "muc_luc"

    elif any(
        marker in labels
        for marker in (
            "tiền sảnh",
            "trạm kiểm thẻ",
            "mã đặt chỗ",
            "mật khẩu",
        )
    ):
        context_id = "tien_sanh"

    # [Bước TODO 4.3] — Tăng reasoning effort
    # khi gặp tình huống phức tạp hoặc lỗi lặp.

    high_risk = (
        context_id == "thu_ngan"
        or has_alert
        or failures >= 2
        or upgrade_requested
    )

    reasoning_effort = (
        "medium" if high_risk else "low"
    )

    if use_visual:
        reason = "visual_shelf_detected"
    elif high_risk:
        reason = "increased_reasoning_for_risk"
    else:
        reason = "cost_efficient_text_reasoning"

    return {
        "model": cheapest_chat_model(),
        "reasoning_effort": reasoning_effort,
        "max_output_tokens": None,
        "temperature": None,
        "send_image": use_visual,
        "use_visual_decision": use_visual,
        "context_id": context_id,
        "subgoal": "",
        "reason": reason,
    }
