# Server beta 93 compatibility refresh

`openagent-framework==1.1.9b93+chatcatalog.3` pins
`openagent-core==1.1.0b144+chatcatalog.3` to reclaim idle session locks and
bound recent model labels. The [previous gateway behavior](chat-catalog-server-2026-12-16.md)
and public versions of the five sibling packages are unchanged.

The paired wheels passed 17 server tests and 19 API scenarios. An HTTP
loopback test verified that the owner could read both messages after a
restart. A second identity saw zero search hits and received HTTP 404 for
the private transcript, both before and after restart. The offline lock
check resolved 161 packages. Both wheel builds matched byte for byte.

Server wheel SHA-256 digest
`66a51f49b60e855fd2b3c06d4b7a2dc4b9265ff195222ef03a1915c6555f0961`.
