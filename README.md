# kohaku-fleet

Fleet & Vault is a KohakuTerrarium extension for trusted SSH compute hosts and environment credentials. Install it through KohakuTerrarium and open **Fleet & Vault** (`Ctrl+Alt+F`). The optional `fleet` plugin adds a short list of selected aliases and credential names to the session prompt; it registers no tools.

## SSH hosts

- Paste an SSH command or URI, or import concrete aliases from your OpenSSH configuration. Fleet preserves your existing config and inserts a managed include; the first change backs up the original config. Use `ssh <alias>`, `scp`, or the commands you already use. An active flag only controls prompt inclusion; it does not change connectivity. GPU labels, notes, and work directories are optional.
- Fleet uses a dedicated host-key alias for each node. On first contact OpenSSH accepts a new key; after that it rejects an unexpected key. Explicitly changing a node's host or port clears only its Fleet-owned old entry. Verify the new server fingerprint independently before trusting it with a password or tokens. SSH aliases and configured jump hosts are trusted operator input.
- **Probe** checks SSH connectivity and uses `nvidia-smi` when available. **Bootstrap** authorizes the selected public key, or generates a Fleet key pair when needed. Before using a password or writing credentials remotely, establish the node's host key with OpenSSH. Bootstrap passwords are not stored. Optional remote environment-file sync writes a persistent `~/.config/kohaku_env.sh` (mode `0600`) and adds one loader to `.bashrc`; do not select this option if you require no remote credential files.

## Credentials

- The local vault uses the operating-system keychain when available. Otherwise it uses a **plaintext** owner-only `secrets.json`; protect the profile with OS permissions or configure a keychain. Windows uses the profile directory's ACL rather than POSIX file-mode isolation. Metadata and the UI do not include secret values.
- In single-user mode enabled credentials are injected into the KT process and its newly launched children. Turning a credential off restores the previous value if Fleet still owns that variable. Existing shells and processes are unaffected. On multi-user hosts global injection and the local wrapper are disabled to prevent sharing credentials between accounts; authenticated administrators can still use explicit SSH management for their scoped inventory.
- `kt-ssh <alias> '<command>'` forwards only explicitly selected credentials through SSH stdin and starts in the node's `workdir` when configured. `kt-ssh --no-cd <alias> '<command>'` skips that change. Forwarding uses Base64 framing inside the encrypted SSH channel, not Base64 as encryption. No remote credential file is created by this command; the remote command and server can still inspect its environment. Do not forward credentials to an untrusted host or use a command that echoes their values.

The optional prompt snapshot is pinned per session; use **Refresh session list** to regenerate it after editing the inventory. See `info("fleet:ssh")` and `info("fleet:credentials")` for usage.

MIT license.
