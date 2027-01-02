use thiserror::Error;

/// Unified error type for `viewer-core`.
#[derive(Debug, Error)]
pub enum ViewerError {
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),

    #[error("unsupported image format: {0}")]
    UnsupportedFormat(String),

    #[error("decode error: {0}")]
    DecodeError(String),

    #[error("format requires optional backend: {0}")]
    NeedsOptionalBackend(String),

    #[error("operation cancelled")]
    Cancelled,

    #[error("invalid crop region: {0}")]
    InvalidCrop(String),

    #[error("encode error: {0}")]
    EncodeError(String),

    #[error("invalid layer: {0}")]
    InvalidLayer(String),

    #[error("invalid page index: {0}")]
    InvalidPage(usize),

    #[error("subprocess backend failed: {0}")]
    SubprocessFailed(String),

    #[error("document requires a password")]
    PasswordRequired,

    #[error("incorrect archive password")]
    WrongPassword,

    #[error("missing archive volume: {0}")]
    MissingVolume(String),

    #[error("archive source changed or removed: {0}")]
    SourceChanged(String),

    #[error("unsupported archive codec: {0}")]
    UnsupportedCodec(String),

    #[error("unsafe archive entry path: {0}")]
    UnsafeArchivePath(String),

    #[error("archive safety limit exceeded: {0}")]
    LimitExceeded(String),

    #[error("corrupt or truncated archive: {0}")]
    CorruptArchive(String),
}

pub type Result<T> = std::result::Result<T, ViewerError>;
