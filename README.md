# MP4Vault

MP4Vault is an interactive terminal app that appends an encrypted file or folder archive to a video. Version **2.3.36** adds an explorer for picking files, a scanner for finding vault videos, and a passphrase-based restore workflow. See the [changelog](CHANGELOG.md) for changes since the Bash release.

## Quick start

Install Python 3, `file`, and OpenSSL. On Termux, the OpenSSL CLI comes from the `openssl-tool` package. The optional Python `cryptography` package provides a second encryption backend. The app automatically prefers it when available and otherwise uses OpenSSL.

```bash
git clone https://github.com/nostafobic-dev/mp4vault.git
cd mp4vault
python3 mp4vault.py
```

Run it in an interactive terminal. At the startup menu, choose **Start MP4Vault**. Use the arrow keys to navigate, Enter to select, and B or Esc to go back. Termux touch users can adjust swipe sensitivity in **Settings**.

## Create and restore vaults

1. In **New Vault**, select a carrier video, then a file or folder. The app packages folders containing files as ZIP archives. Empty directories are omitted.
2. Choose the output location and set a passphrase. Keep both the complete vault video and the passphrase.
3. In **Restore Vault**, select the vault video, enter its passphrase, and choose where to save the recovered file. For a folder backup, unpack the recovered ZIP.

Use **Scanner** to look for vault videos in a folder. **History** lists locally recorded public backup information. Use **Tools** for runtime diagnostics, history export, temporary-file cleanup, or launcher installation.

## Storage and compatibility

The vault consists of the original video followed by encrypted data and a public footer and trailer. The original filename, file size, SHA-256 digest, and optional note are encrypted. A file inspection can detect the appended bytes. Video services and editors can rewrite uploads or exports, so confirm that a downloaded copy restores successfully before relying on it as a backup. Keep free disk space for temporary files during creation and recovery.

Settings and SQLite history live in `~/.config/mp4vault/`, or in `$XDG_CONFIG_HOME/mp4vault/` when that variable is set.

### Bash 1.0.0 backups

Use `bash mp4vault.sh` to restore a V1 backup with its original offset key and, if applicable, its passphrase. To move a backup to V2, extract it with V1 and create a fresh vault with the Python app.

## License

[MIT](LICENSE). Created by Mr. Root.
