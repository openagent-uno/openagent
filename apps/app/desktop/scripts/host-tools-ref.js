// Legacy native releases used the unqualified tag shared with the server.
// A stable native build has its own namespace, separate from the Python guest.
function matchesHostToolsRef({version, source_ref}) {
  if (typeof version !== 'string') return false;
  return (/^[0-9]+\.[0-9]+\.[0-9]+$/.test(version) && source_ref === `host-tools-v${version}`) ||
    (/^(?:0\.[0-9]+\.[0-9]+|[0-9]+\.[0-9]+\.[0-9]+b[0-9]+)$/.test(version) && source_ref === `v${version}`);
}

module.exports = { matchesHostToolsRef };
