# OpenAgent App 1.1.2

## Conversation recovery

If a correction fails while an earlier turn is still running, keep the
conversation open. The app can pick up the earlier answer from saved history,
including when a partial answer was already visible. Recovery checks the
selected conversation and never sends either message again. A repeated error
from the same turn appears once. Separate requests keep their own messages,
even when the text matches.

## Models and rich replies

The model picker keeps speed and reasoning effort visible and refreshes the
available choices from the provider catalog. Settings show quota windows
reported by supported subscription providers.

Rich replies can display authorized media, interactive maps and action
receipts. Selecting a place keeps its marker in view. Receipts stay available
across devices and retries when the connected server supports them.

## Browser actions

On devices that support compact browser observations, the agent can inspect
the controls that appear after opening a page, clicking or filling a field in
the same step. This can save a separate page read. Existing device consent
and target permissions still apply.

## Updating

The [desktop downloads](https://openagent.uno/downloads) and automatic update
feed use the same installers for macOS, Windows and Linux. Update in place to
keep the current profile, paired agents and permissions. Installations that
still use a retired update URL need a manual upgrade.
