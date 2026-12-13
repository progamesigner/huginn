from enum import IntEnum, unique


# NOTE: every code the API answers with lives in this one table; the number is the
# code and the name is the error, so neither can drift from the other or repeat
@unique
class Code(IntEnum):
    UNKNOWN_ERROR = 0
    UNAUTHORIZED = 1
    FORBIDDEN_AGENT = 2
    CONVERSATION_BUSY = 3
    UNROUTABLE_REQUEST = 4
    TURN_FAILED = 5
    INVALID_REQUEST = 6
    BLOB_NOT_FOUND = 7
    ATTACHMENT_TOO_LARGE = 8
    UNSUPPORTED_ATTACHMENT = 9
    INVALID_ATTACHMENT = 10
    RUN_NOT_FOUND = 11
    FORBIDDEN_EXECUTOR = 12
    RUN_CONFLICT = 13
    ATTEMPT_CONFLICT = 14
    INVALID_RUN = 15
    FORBIDDEN_RUNS = 16
    CONVERSATION_NOT_FOUND = 17
    TURN_NOT_FOUND = 18
    REPLAY_CAPACITY = 19
    IDEMPOTENCY_CONFLICT = 20
    RUN_BLOB_NOT_FOUND = 21
    RUN_BLOB_TOO_LARGE = 22
    FORBIDDEN_TARGET = 23
    IDEMPOTENCY_MISMATCH = 24
    IDEMPOTENCY_IN_PROGRESS = 25
