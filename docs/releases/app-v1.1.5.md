# OpenAgent App 1.1.5

The desktop app reports its operating system so the agent can distinguish
its own host from your connected device. On macOS, background controls
can now identify windows of equal size whose accessibility titles include
the application name. Ambiguous matches still stop before input.

The desktop connection now reports a failed helper startup before offering
local tools. Reconnect after resolving any permission or startup problem.
Existing macOS Accessibility and Screen Recording requirements still apply.
A sign-in prompt in the agent's browser only describes that browser profile.

Use Server 1.1.16 for the corresponding discovery and action checks.
Existing conversations and device pairings stay in place.

Assistant text masks inline password literals after an explicit password
label during streaming, history display and copying. Rotate any credentials
already disclosed. This change leaves stored conversations intact.
