# Support escalation — FIX API logon rejected (`RET_ACCOUNT_DISABLED`)

Ready to send to **BlackBull Markets support**. Copy, replace `<ACCOUNT LOGIN>`, send.

> **The account number is deliberately a placeholder here** so this file can live in the repo.
> Substitute your own before sending — and **never paste the FIX password** into a ticket.

---

**Subject:** FIX API Logon rejected with `RET_ACCOUNT_DISABLED` — demo account `<ACCOUNT LOGIN>`

**Body:**

Hello,

I'm connecting to the cTrader FIX API on demo account `<ACCOUNT LOGIN>`. The TCP/TLS connection succeeds, but the server rejects the Logon during the account validation phase with `RET_ACCOUNT_DISABLED`.

**What I observe:**

- TLS connects successfully to both endpoints: `demo.cfixapi.com:5212` (TRADE) and `demo.cfixapi.com:5211` (QUOTE).
- The Logon is accepted as well-formed; the engine replies with a Logout carrying `58=RET_ACCOUNT_DISABLED`.
- Connecting TRADE first (then QUOTE once TRADE is active) makes no difference — same error either way.
- Both `TargetCompID` values (`CSERVER` and `cServer`) give the same result.

**Two checks that may help narrow it down:**

1. Sending a **deliberately incorrect password** returns a **different** error, `RET_INVALID_DATA`. So the credential appears to be *accepted*, and the account state is what fails afterwards.
2. **Spotware's own `ctrader-fix` reference library reproduces the identical `RET_ACCOUNT_DISABLED`** using the same credentials and endpoints. So this does not appear to be client-side.

**Could you please check from the Manager side:**

1. Is **FIX API enabled** for account `<ACCOUNT LOGIN>` — and for the demo account group it belongs to?
2. Is the account **fully active**, rather than archived or expired?
3. Is FIX API **available on retail demo accounts at all**? If it is restricted to institutional accounts, please let me know what would be required.

I can provide redacted FIX logs and the Logon message on request.

Thank you.

---

## Why this version is shaped this way

- **Evidence before conclusion.** The draft says what was *observed* (a wrong password yields a different error) rather than asserting "my engine authenticates successfully". An inference can be argued with; a reproducible observation cannot.
- **The vendor-library line removes the easiest deflection.** Without it, the standard reply is "please check your integration". With it, they must look at the account.
- **Question 3 asks instead of assuming.** BlackBull's own marketing describes FIX API as *"available for institutional account holders"*, while Spotware documents it as free to every cTrader account holder. If the broker gates it, no toggle will fix this — so the question is whether it is available at all, not whether a switch is on.
- **"Personal account", not "hobby".** Calling it a hobby invites "we don't enable that for hobby accounts."

## Second escalation — cTrader Open API availability

FIX was refused (D-026). The Open API is a **different product with a different access model** —
user-authorized OAuth rather than a broker-provisioned entitlement — so it is worth asking
separately. Keep it short; the point is a yes/no plus the condition.

---

**Subject:** cTrader Open API availability for retail clients — demo account `<ACCOUNT LOGIN>`

Hello,

Thank you for the clear answer regarding FIX API — understood that it is not available to retail
clients.

Could you please confirm whether the **cTrader Open API** (the OAuth application API, not FIX) is
available to retail clients on a demo account?

My understanding is that the Open API is authorised per-application through a cTrader ID rather
than provisioned per-account by the broker, so I want to check whether that path is open to retail
accounts at BlackBull before I invest time in it.

If it is available, could you confirm:
1. Whether it can be used on a **demo** account, and
2. Whether the API is enabled by default or requires a request.

If it is not available to retail clients either, please let me know, and I will not pursue it
further.

Thank you.

---

## Why ask rather than just try

The OAuth path is testable directly — register an app and attempt authorisation — so this email is
not strictly necessary. It is still worth sending, because:

- It is one line of effort and removes a week of building on an assumption.
- **D-018's lesson:** we already lost time on a broker-access assumption that a review site got
  wrong. BlackBull's own policy has proven to be the authoritative source, and now they have
  answered once, so asking again is cheap and they are responsive.
- If the answer is no, the fallback (change broker) is a much larger decision, and it is better
  made with a definitive answer than a guess.

---

## Do not include, in any message

- **The FIX password, in any form.** Nothing above requires it, and no support question needs it.
- **If you attach logs, redact `554=` first.** `scripts/dump_logon.py` produces a redacted Logon
  for exactly this purpose.
- **The account trading password.** It is not the FIX password and is never needed either.
