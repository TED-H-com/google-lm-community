"""Archive errors carry a stable code, an HTTP status and a sentence a person can act on."""


class ArchiveError(Exception):
    code = "archive_error"
    status = 422
    exit_code = 1

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class UnsupportedArchive(ArchiveError):
    code = "archive_unsupported"
    exit_code = 3


class ArchiveDamaged(ArchiveError):
    code = "archive_damaged"
    exit_code = 3


class ArchiveTruncated(ArchiveError):
    code = "archive_truncated"
    exit_code = 3


class WrongPassphrase(ArchiveError):
    code = "archive_wrong_passphrase"
    exit_code = 3


class PassphraseRequired(ArchiveError):
    code = "archive_passphrase_required"
    exit_code = 3


class ArchiveNotEncrypted(ArchiveError):
    code = "archive_not_encrypted"
    exit_code = 3


class ArchiveTooLarge(ArchiveError):
    code = "archive_too_large"
    status = 413
    exit_code = 3


class PassphraseTooShort(ArchiveError):
    code = "passphrase_too_short"
    exit_code = 2


class ArchiveTooNew(ArchiveError):
    code = "archive_newer"
    status = 409
    exit_code = 4


class NotEmpty(ArchiveError):
    code = "notebook_not_empty"
    status = 409
    exit_code = 4


class NotPrepared(ArchiveError):
    code = "notebook_not_prepared"
    status = 409
    exit_code = 4


class ConfirmationMismatch(ArchiveError):
    code = "confirmation_mismatch"
    status = 409
    exit_code = 4


class RestoreIncomplete(ArchiveError):
    code = "restore_incomplete"
    status = 409
    exit_code = 4


class RestoreRunning(ArchiveError):
    code = "restore_running"
    status = 409
    exit_code = 4


class MigrationRunning(ArchiveError):
    code = "migration_running"
    status = 409
    exit_code = 4


class SnapshotTooOld(ArchiveError):
    code = "snapshot_too_old"
    status = 503


class UnsupportedColumn(ArchiveError):
    code = "unsupported_column"
    status = 409


class SchemaMismatch(ArchiveError):
    code = "schema_mismatch"
    status = 409


class VerificationFailed(ArchiveError):
    code = "verification_failed"
    status = 500


class RestoreFailed(ArchiveError):
    code = "restore_failed"
    status = 500
