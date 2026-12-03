# DNS message header (RFC 1035 §4.1.1)

The header is 12 bytes (96 bits), big-endian.

| Offset (bytes) | Bits | Field | Meaning |
|---|---|---|---|
| 0–1 | 16 | ID | Identifier copied from the query into the response |
| 2 | 1 | QR | 0 = query, 1 = response |
| 2 | 4 | Opcode | 0 = QUERY, 1 = IQUERY (obsolete), 2 = STATUS |
| 2 | 1 | AA | Authoritative answer |
| 2 | 1 | TC | Truncated |
| 2 | 1 | RD | Recursion desired |
| 3 | 1 | RA | Recursion available |
| 3 | 3 | Z | Reserved, must be 0 |
| 3 | 4 | RCODE | 0 NoError, 1 FormErr, 2 ServFail, 3 NXDomain, 4 NotImp, 5 Refused |
| 4–5 | 16 | QDCOUNT | Number of entries in the question section |
| 6–7 | 16 | ANCOUNT | Number of resource records in the answer section |
| 8–9 | 16 | NSCOUNT | Number of name server records in the authority section |
| 10–11 | 16 | ARCOUNT | Number of resource records in the additional section |
