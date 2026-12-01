# Changelog

## 2.3.36

This release covers the changes from the repository's Bash 1.0.0 release to Python 2.3.36.

### Vault format and recovery

- Added a versioned vault format with an encrypted capsule, public JSON footer, and trailer. Restore locates the capsule automatically using the trailer. Keep the complete vault video and its passphrase.
- Vault creation now requires a passphrase. V2 derives separate encryption and authentication keys with scrypt, encrypts with AES-256-CTR, and authenticates vault data with HMAC-SHA256.
- Moved the original filename, payload size, SHA-256 digest, and optional note into the encrypted capsule. The public footer includes the backup ID, creation time, format version, encryption parameters, and ciphertext length.
- Restore verifies authentication, payload size, and SHA-256 before placing the recovered file at its destination. It suggests the original filename and accepts an override.
- Added ZIP packaging for folder payloads. Restore returns the ZIP for unpacking separately.
- Added chunked I/O, progress feedback, disk-space checks, temporary staging files, and interrupt cleanup for registered temporary files.

### Terminal interface

- Replaced the Bash numeric menus with an interactive Python terminal interface, a startup dashboard, guided New Vault and Restore Vault flows, and compact layouts for narrow terminals.
- Added a file explorer with location shortcuts, path entry, search, file details, and file-type filtering for the active workflow.
- Added keyboard navigation and Termux touch support. Swipe sensitivity ranges from 1 to 30 and defaults to 21. UI settings also include themes and display timezones.
- Added persistent settings for default folders, recursive scanning, overwrite confirmation, public history, dependency installation prompts, and crypto backend selection.

### Scanner, history, and tools

- Added a folder scanner that identifies V2 vaults and reads their public metadata. Scanning identifies the vault format. Passphrase-based verification checks its contents.
- Added local SQLite history for public backup records, with JSON export.
- Added a startup dependency check, System Doctor, temporary-file cleanup, and a launcher installer. The application also includes an About screen and a Google Photos workflow guide.

### Runtime and compatibility

- The V2 entry point is `python3 mp4vault.py`. Its startup check requires `file` and `openssl`. It can use Python's optional `cryptography` package or the OpenSSL CLI with the same vault format.
- V2 stores settings in `config.json` and public history in `index.sqlite3` under the MP4Vault configuration directory. Bash 1.0.0 used `~/.mp4vault.conf`.
- Restore Bash 1.0.0 backups with `bash mp4vault.sh`, the original byte offset, and the passphrase if the old payload was encrypted. To migrate, restore the payload with V1 and create a new vault with V2.

## 1.0.0

- Interactive Bash CLI for appending a file to a video and extracting it with the carrier's original byte size as the offset key.
- Optional AES-256-CBC encryption with PBKDF2, file selection, persistent folder defaults, and overwrite and disk-space checks.
