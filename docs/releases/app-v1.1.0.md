# OpenAgent App 1.1.0

The stable desktop app is built for Apple Silicon and Intel macOS, x64 and
ARM64 Windows, and x64 and ARM64 Linux. This release includes client resource
list recovery, bounded rendering work for large Vault graphs, and session usage
with an explicit agent handoff.

Canonical beta installations can select **Help → Check for Updates** to install
1.1.0. After the restart, the App uses the stable channel and checks
automatically. Update metadata on both channels points to the same signed
macOS app or the corresponding Windows or Linux installer. The installed App
continues to use its existing profile, agent connections and device consents.

Installations that still use a retired repository feed can install the new
App at the existing location. See
[the canonical release](https://github.com/openagent-uno/openagent/releases/tag/app-v1.1.0)
and [the migration procedure](../release-consolidation.md).
