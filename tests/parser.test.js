// Run: node tests/parser.test.js
const assert = require("assert");
const P = require("../web/parser.js");

function one(text) { return P.parse(text, "t.log").entries; }

// 1. Etisalat format (original project)
let e = one(`03:27:08.373 PM : [8f2a-11aa-bb] 5ms Total POST /EtisalatAPIService/login 200
03:27:08.478 PM : [8f2a-11aa-bb] CheckClient:{"NationalID":"29001011234567","Mobile":"01012345678"}`);
assert.strictEqual(e.length, 2);
assert.strictEqual(e[0].cid, "8f2a-11aa-bb");
assert.strictEqual(e[0].method, "POST");
assert.strictEqual(e[0].status, 200);
assert.strictEqual(e[0].dur, 5);
assert.strictEqual(e[0].tod, 15 * 3600 + 27 * 60 + 8.373);

// 2. log4net with multi-line stack trace
e = one(`2026-11-11 10:00:01,123 [12] ERROR App.Payment - Payment failed for 5521
System.InvalidOperationException: Sequence contains no elements
   at System.Linq.Enumerable.First[TSource](IEnumerable\`1 source)
   at App.Payment.Pay() in C:\\src\\Payment.cs:line 42
2026-11-11 10:00:02,000 [12] INFO  App.Payment - ok`);
assert.strictEqual(e.length, 2);
assert.strictEqual(e[0].level, "error");
assert.strictEqual(e[0].exc, "System.InvalidOperationException");
assert.ok(e[0].text.includes("line 42"));
assert.strictEqual(e[1].level, "info");

// 3. Serilog default + ASP.NET request log
e = one(`2026-11-11 10:00:01.123 +02:00 [INF] HTTP GET /api/clients/123 responded 404 in 12.5 ms
2026-11-11 10:00:01.200 +02:00 [WRN] Slow query`);
assert.strictEqual(e[0].level, "info");
assert.strictEqual(e[0].status, 404);
assert.strictEqual(e[0].dur, 12.5);
assert.strictEqual(e[0].ep, "GET /api/clients/{n}");
assert.strictEqual(e[1].level, "warn");

// 4. NLog pipes + D/M/Y
e = one(`11/11/2026 13:05:00.5|ERROR|Worker|Timeout calling iScore
12/11/2026 13:05:01.5|INFO|Worker|done`);
assert.strictEqual(e[0].level, "error");
assert.ok(e[0].hasDate);
assert.strictEqual(new Date(e[0].ts).getUTCDate(), 11);

// 5. IIS W3C
e = one(`#Software: Microsoft Internet Information Services 10.0
#Fields: date time s-ip cs-method cs-uri-stem cs-uri-query s-port cs-username c-ip cs(User-Agent) cs(Referer) sc-status sc-substatus sc-win32-status time-taken
2026-11-11 08:00:00 10.0.0.1 POST /api/login - 443 - 10.0.0.9 Mozilla/5.0 - 500 0 0 1234`);
assert.strictEqual(e.length, 1);
assert.strictEqual(e[0].status, 500);
assert.strictEqual(e[0].dur, 1234);
assert.strictEqual(e[0].level, "error");

// 6. JSON / CLEF
e = one(`{"@t":"2026-11-11T08:00:00.000Z","@mt":"User {Id} logged in","@l":"Warning","Id":5}`);
assert.strictEqual(e[0].level, "warn");
assert.ok(e[0].hasDate);

// 7. Plain text (no timestamps) -> one entry per line
e = one(`hello world\nsecond line has an error\nthird`);
assert.strictEqual(e.length, 3);
assert.strictEqual(e[1].level, "error");
assert.ok(e[1].lvInf);

// 8. Signature groups numbers/guids
assert.strictEqual(P.signature("Timeout after 30 s for 3f2504e0-4f89-11d3-9a0c-0305e82c3301"),
                   P.signature("Timeout after 45 s for 9a2504e0-4f89-11d3-9a0c-0305e82c3301"));

// 9. ASP.NET console format
e = one(`fail: Microsoft.AspNetCore.Server.Kestrel[13]
      Connection id "0HN" bad request
info: Microsoft.Hosting.Lifetime[0]
      Now listening on: http://localhost:5000`);
assert.strictEqual(e.length, 2);
assert.strictEqual(e[0].level, "error");

// 10. Midnight rollover for time-only logs
e = one(`11:59:59.000 PM : [aaaaaaaa-1] a\n12:00:01.000 AM : [aaaaaaaa-2] b`);
assert.ok(e[1].ts > e[0].ts);

console.log("parser tests: all passed");
