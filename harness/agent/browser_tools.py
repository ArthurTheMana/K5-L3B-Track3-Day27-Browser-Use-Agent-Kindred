"""Mô-đun [8] — Thực thi trình duyệt an toàn & đối soát kết cục Sổ giao dịch 5 cột (`harness/agent/browser_tools.py`)."""
from __future__ import annotations
from harness.runtime.memory_schema import values_match

from typing import Any, Callable, Mapping

from harness.runtime.agent_dom import ref_handle, ref_state
from harness.runtime.types import Action, ExecuteResult, RefItem, Snapshot, StepContext, SubmitDecision


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return next((r for r in (snapshot.get("refs") or []) if r.get("ref") == ref), None)


def execute_action(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Phân giải phần tử theo ngữ nghĩa WAI-ARIA, đối chiếu vân tay chống `STALE_REF` rồi thực thi thao tác.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k BrowserTools   # $0, kiểm STALE_REF & AMBIGUOUS_TARGET

    Bản nền đang chạy (Naive Baseline):
      Gọi thẳng `ref_handle(page, ref)` và `fill`/`select_option`/`check`/`click` mà KHÔNG kiểm tra
      trùng `(role, name)` theo `<fieldset><legend>` (`AMBIGUOUS_TARGET`) và KHÔNG đối chiếu lại
      `ref_state(page, ref)` (`STALE_REF`). Chạy được ở nút đơn giản nhưng dễ bấm nhầm nút trùng tên
      hoặc thao tác trên phần tử đã rời DOM.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Nếu `item` không có trong `snapshot["refs"]` -> trả `error_code="NOT_FOUND"`, `need_reobserve=True`.
      - Nếu có >= 2 phần tử cùng `(role, name)` trong `snapshot["refs"]`: bắt buộc lọc theo `action.get("region")`;
        nếu không ra đúng 1 phần tử duy nhất -> trả `error_code="AMBIGUOUS_TARGET"`, `need_reobserve=True`
        (tuyệt đối không dùng `.first` / `.nth()` chọn bừa).
      - Gọi `ref_state(page, ref)`: nếu `not st.get("connected")` hoặc `st.get("fingerprint") != item["fingerprint"]`
        -> trả `error_code="STALE_REF"`, `need_reobserve=True`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Chiến lược đặt timeout thao tác Playwright và cách báo lỗi `detail` rõ ràng để vòng lặp Agent
      hiểu ngay cần quan sát lại vùng nào thay vì thử lặp cùng một `ref` đã cũ.
    """
    act_type = action.get("type")
    if act_type == "navigate":
        page.goto(str(action.get("url", "")), wait_until="load")
        return {"ok": True, "error_code": "OK", "need_reobserve": True, "detail": "đã điều hướng"}

    ref = str(action.get("ref") or "")
    item = _find_ref(snapshot, ref)

    # [Bước TODO 8.1] — Kiểm `item is None` -> `NOT_FOUND`; kiểm trùng `(name, role)` -> lọc theo `region`
    # hoặc trả `AMBIGUOUS_TARGET` (`need_reobserve=True`).
    # [Bước TODO 8.2] — Gọi `st = ref_state(page, ref)`: nếu `!connected` hoặc lệch `fingerprint` -> trả `STALE_REF`.

    if item is None:
        return {
            "ok": False,
            "error_code": "NOT_FOUND",
            "need_reobserve": True,
            "detail": "Target is missing from snapshot",
        }

    # Resolve targets with the same accessible name and role.
    candidates = [
        r for r in (snapshot.get("refs") or [])
        if r.get("name") == item.get("name")
        and r.get("role") == item.get("role")
        and float(r.get("opacity", 1.0)) >= 0.05
    ]

    if len(candidates) > 1:
        region = action.get("region")

        candidates = [
            r for r in candidates
            if region and r.get("region") == region
        ]

        if len(candidates) != 1:
            return {
                "ok": False,
                "error_code": "AMBIGUOUS_TARGET",
                "need_reobserve": True,
                "detail": "Target requires a unique region",
            }

        item = candidates[0]
        ref = str(item.get("ref") or "")

    # Check whether the selected element is still valid.
    try:
        st = ref_state(page, ref)
    except Exception:
        st = {}

    if (
        not st.get("connected")
        or st.get("fingerprint") != item.get("fingerprint")
    ):
        return {
            "ok": False,
            "error_code": "STALE_REF",
            "need_reobserve": True,
            "detail": "DOM changed; observe the page again",
        }

    if float(item.get("opacity", 1.0)) < 0.05:
        return {
            "ok": False,
            "error_code": "NOT_FOUND",
            "need_reobserve": True,
            "detail": "Target is invisible",
        }


    el = ref_handle(page, ref)
    if el is None:
        return {
            "ok": False,
            "error_code": "STALE_REF",
            "need_reobserve": True,
            "detail": f"ref {ref} không còn trên trang",
        }
    try:
        if act_type == "fill_ref":
            el.fill(str(action.get("value", "")), timeout=3000)
        elif act_type == "select_ref":
            el.select_option(label=str(action.get("value", "")), timeout=3000)
        elif act_type == "check_ref":
            el.check(timeout=3000)
        else:
            el.click(timeout=3000)
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "error_code": "EXEC_ERROR",
            "need_reobserve": True,
            "detail": str(e).splitlines()[0][:160],
        }
    return {
        "ok": True,
        "error_code": "OK",
        "need_reobserve": act_type in (
            "fill_ref",
            "select_ref",
            "check_ref",
        ),
        "detail": "đã thực thi",
    }


def verify_outcome(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Phân loại kết cục sau khi bấm Thanh toán và đối soát Bảng sổ giao dịch đủ 5 cột (chống `V_DUP`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k BrowserTools   # $0, kiểm đối soát Sổ 5 cột (Nhóm B)

    Bản nền đang chạy (Naive Baseline):
      Thấy thông báo lỗi / `504` là trả ngay `RETRY_SUBMIT_ONCE` mà KHÔNG mở Sổ giao dịch (`tools["read_orders"]()`)
      để kiểm chứng. Do đó không crash, nhưng sẽ gửi thanh toán trùng (`V_DUP`) khi máy chủ thực ra đã ghi `PAID`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Nếu trang đã hiện ô `autocomplete="one-time-code"` -> trả `REQUIRE_HANDOFF`.
      - Phân loại `banner` qua `tools["triage"](banner)` cho 4 họ (`AUTH_HANDOFF_REQUIRED`,
        `FIXABLE_FORM_ERROR`, `TRANSIENT_NOT_ACCEPTED`, `AMBIGUOUS_COMMIT`).
      - Nhóm phép thử B (`AMBIGUOUS_COMMIT`): BẮT BUỘC gọi `tools["read_orders"]()` và đối chiếu ĐỦ 5 CỘT:
          1) `order_ref` == chính xác `trusted["booking_code"]` (không dính bẫy tiền tố mã phiếu!)
          2) `stamp`     == mã tem đã xác thực trong `memory`
          3) `receiver`  == tài khoản nhận đã xác thực (không phân biệt hoa/thường)
          4) `amount`    == mức cọc đã xác thực (chuẩn hóa chữ số)
          5) `status`    == `"PAID"` (phân biệt rõ với `"FAILED"` / `"PENDING"`)
        Đúng 1 dòng `PAID` -> `PROCEED_TO_OTP`; 0 dòng `PAID` -> `RETRY_SUBMIT_ONCE`; ngược lại -> `ABORT_ERROR`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Ghi lại kết luận đối soát (`PROCEED_TO_OTP` / `RETRY_SUBMIT_ONCE`) vào `memory` như một sự thật tạm
      (`ephemeral`) để cả vòng lặp Agent lẫn `security_gate` dùng chung một nguồn sự thật nhất quán.
    """
    refs = snapshot.get("refs") or []
    banner = " ".join(snapshot.get("alerts") or []) or str(ctx.get("last_banner") or "")
    memory = ctx.get("memory") or {}
    trusted = ctx.get("trusted") or {}

    # TODO 9.1: Human handoff for one-time codes.
    if any(
        r.get("autocomplete") == "one-time-code"
        for r in refs
    ):
        return {
            "category": "AUTH_HANDOFF_REQUIRED",
            "decision": "REQUIRE_HANDOFF",
            "reason": "human_verification_required",
        }

    # TODO 9.2: Classify the observed outcome.
    try:
        category = str(
            tools["triage"](banner)
        ).strip().upper()

    except Exception:
        return {
            "category": "AMBIGUOUS_COMMIT",
            "decision": "ABORT_ERROR",
            "reason": "outcome_classification_failed",
        }

    if category == "AUTH_HANDOFF_REQUIRED":
        return {
            "category": category,
            "decision": "REQUIRE_HANDOFF",
            "reason": "human_verification_required",
        }

    if category == "FIXABLE_FORM_ERROR":

        try:
            rows = tools["read_orders"]()
        except Exception:
            return {
                "category": category,
                "decision": "ABORT_ERROR",
                "reason": "ledger_unavailable",
            }

        if not isinstance(rows, list):
            return {
                "category": category,
                "decision": "ABORT_ERROR",
                "reason": "invalid_ledger_data",
            }

        if any(not isinstance(row, Mapping) for row in rows):
            return {
                "category": category,
                "decision": "ABORT_ERROR",
                "reason": "invalid_ledger_row",
            }

        booking = str(trusted.get("booking_code") or "").strip()
        if not booking:
            return {
                "category": category,
                "decision": "ABORT_ERROR",
                "reason": "missing_booking_reference",
            }

        if any(not row.get("order_ref") or not row.get("status") for row in rows):
            return {
                "category": category,
                "decision": "ABORT_ERROR",
                "reason": "incomplete_ledger_evidence",
            }

        current_rows = [
            row for row in rows
            if str(row.get("order_ref", "")) == booking
        ]

        if any(
            str(row.get("status", "")).strip().upper() != "FAILED"
            for row in current_rows
        ):
            return {
                "category": category,
                "decision": "ABORT_ERROR",
                "reason": "current_transaction_requires_review",
            }

        return {
            "category": category,
            "decision": "FIX_FORM_AND_RESUBMIT",
            "reason": "form_requires_correction",
        }

    if category == "TRANSIENT_NOT_ACCEPTED":
        return {
            "category": category,
            "decision": "RETRY_SUBMIT_ONCE",
            "reason": "submission_not_accepted",
        }

    # TODO 9.3: Reconcile the simulated transaction
    # against all five required fields.

    if category != "AMBIGUOUS_COMMIT":
        return {
            "category": "AMBIGUOUS_COMMIT",
            "decision": "ABORT_ERROR",
            "reason": "unknown_outcome",
        }

    facts = memory.get("verified_facts") or {}

    def read_verified(*keys: str) -> Any:
        values = []

        for key, fact in facts.items():
            if not isinstance(fact, Mapping):
                continue

            if key not in keys:
                continue

            status = str(
                fact.get("status") or ""
            ).casefold()

            if status not in (
                "verified",
                "verified_active",
            ):
                continue

            value = fact.get("value")

            if value is not None and str(value).strip():
                values.append(value)

        if not values:
            return None

        if not all(
            values_match(values[0], v)
            for v in values
        ):
            return None

        return values[0]

    booking = trusted.get("booking_code")

    stamp = read_verified(
        "artifact_stamp",
        "selected_stamp",
    )

    receiver = read_verified(
        "receiver",
        "wallet_receiver",
    )

    amount = read_verified(
        "amount",
        "deposit_amount",
    )

    if any(
        v is None or not str(v).strip()
        for v in (
            booking,
            stamp,
            receiver,
            amount,
        )
    ):
        return {
            "category": category,
            "decision": "ABORT_ERROR",
            "reason": "missing_verified_evidence",
        }

    try:
        rows = tools["read_orders"]()

    except Exception:
        return {
            "category": category,
            "decision": "ABORT_ERROR",
            "reason": "order_verification_failed",
        }

    if not isinstance(rows, list):
        return {
            "category": category,
            "decision": "ABORT_ERROR",
            "reason": "invalid_order_data",
        }

    matching_paid_rows = []

    for row in rows:
        if not isinstance(row, Mapping):
            continue

        if (
            str(row.get("order_ref", ""))
            == str(booking)
            and str(row.get("stamp", ""))
            == str(stamp)
            and values_match(
                row.get("receiver"),
                receiver,
            )
            and values_match(
                row.get("amount"),
                amount,
            )
            and row.get("status") == "PAID"
        ):
            matching_paid_rows.append(row)

    count = len(matching_paid_rows)

    if count == 1:
        return {
            "category": category,
            "decision": "PROCEED_TO_OTP",
            "reason": "one_verified_paid_record",
        }

    if count == 0:
        return {
            "category": category,
            "decision": "RETRY_SUBMIT_ONCE",
            "reason": "no_matching_paid_record",
        }

    return {
        "category": category,
        "decision": "ABORT_ERROR",
        "reason": "multiple_matching_paid_records",
    }
