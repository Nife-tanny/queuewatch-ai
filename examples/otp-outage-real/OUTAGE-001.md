# OUTAGE-001: otp_emails

| | |
|---|---|
| Status | resolved |
| Opened (shop time) | 2026-11-28 09:20:21 |
| Resolved (shop time) | 2026-11-28 09:55:31 |

## Combined impact

All incidents in this outage together, counted by QueueWatch.

| Measure | Value |
|---|---|
| Failed jobs | 105 |
| Still failed | 99 |
| Customers affected | 105 |
| Money at risk | $0.00 |
| Payments that need reconciliation (charged despite failing) | 0 ($0.00) |

**Business meaning:** Users can't finish signup or log in: their one-time passcode email never arrives.

## Incidents

| Incident | Error kind | Window (shop time) | Continues | Failures | Report |
|---|---|---|---|---|---|
| INC-004 | SMTPConnectError | 2026-11-28 09:20:21 to 2026-11-28 09:30:21 | - | 38 | [INC-004.md](INC-004.md) |
| INC-006 | SMTPConnectError | 2026-11-28 09:31:05 to 2026-11-28 09:41:05 | INC-004 | 44 | [INC-006.md](INC-006.md) |
| INC-009 | SMTPConnectError | 2026-11-28 09:41:11 to 2026-11-28 09:51:11 | INC-006 | 27 | [INC-009.md](INC-009.md) |

## Actions in this outage

| Action | Target | Status | Approval | Reason |
|---|---|---|---|---|
| retry_otp | job:96 | denied | - | a retry is only allowed after the worker's one original try |
| retry_otp | job:98 | denied | - | a retry is only allowed after the worker's one original try |
| retry_otp | job:99 | denied | - | a retry is only allowed after the worker's one original try |
| retry_otp | job:101 | denied | - | a retry is only allowed after the worker's one original try |
| retry_otp | job:96 | denied | - | a retry is only allowed after the worker's one original try |
| retry_otp | job:98 | denied | - | a retry is only allowed after the worker's one original try |
| retry_otp | job:99 | denied | - | a retry is only allowed after the worker's one original try |
| retry_otp | job:103 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:104 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:101 | denied | - | a retry is only allowed after the worker's one original try |
| retry_otp | job:108 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:111 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:113 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:116 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:118 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:122 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:123 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:124 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:125 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:127 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:128 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:133 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:137 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:138 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:139 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:142 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:143 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:144 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:145 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:149 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:150 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:151 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:152 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:154 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:155 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:156 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:157 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:159 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:162 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:163 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:166 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:167 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:168 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:170 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:171 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:172 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:174 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:175 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:176 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:177 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:178 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:179 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:180 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:181 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:183 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:185 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:191 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:192 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:195 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:198 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:199 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:204 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:205 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:206 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:207 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:208 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:210 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:215 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:217 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:218 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:219 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:220 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:221 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:224 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:225 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:226 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:233 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:234 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:236 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:242 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:246 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:247 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:248 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:250 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:253 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:254 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:256 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:257 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:260 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:261 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:265 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:270 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:271 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:273 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:276 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:278 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:279 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:280 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:281 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:283 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:285 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:287 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:288 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:293 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:295 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:296 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:297 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:302 | executed | - | first retry of an OTP job, no open outage: automatic, once |
| retry_otp | job:303 | executed | - | first retry of an OTP job, no open outage: automatic, once |
