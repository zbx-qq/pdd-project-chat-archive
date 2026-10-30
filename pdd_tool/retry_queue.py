"""Delayed retries without occupying a processing slot or sharing browser handles."""
from dataclasses import dataclass


@dataclass(frozen=True)
class RetryLater:
    item: dict
    delay: float


RETRY_DELAYS = (15, 30)
TRANSIENT_FILL_ERRORS = {
    'CATEGORY_ITEM_MISSING', 'PRODUCT_FORM_UNCONFIRMED', 'MERCHANT_TRANSITION_UNCONFIRMED',
    'FILL_UPLOAD_TIMEOUT', 'FILL_UPLOAD_MENU_BLOCKED', 'FILL_UPLOAD_ENTRY_COVERED',
    'FILL_FORM_LOADING', 'FILL_FILE_CHOOSER_MISSING', 'FILL_SPEC_ADD_TIMEOUT',
    'FILL_SPEC_ADD_NOT_CONFIRMED', 'FILL_SKU_CHANGED', 'FILL_SKU_INCOMPLETE',
}


def retryable_fill(error):
    code=getattr(error,'code',type(error).__name__)
    return code in TRANSIENT_FILL_ERRORS or code=='TimeoutError' or bool(getattr(error,'retryable_upload',False))
