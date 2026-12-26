# JoinMarket-NG for Bitcoin BLAKE2b (BTC)

This branch (`xbt`) is a small, auditable patch on top of upstream
JoinMarket-NG **0.44.1** (tag `0.44.1`, commit
`3dc893bc5a9bb30ae63ffd42c40d7c3456313183`) that makes it safe to run
CoinJoins on the Bitcoin BLAKE2b chain (BTC, which moved to BLAKE2b proof of
work at height 961640; its node is Bitcoin Knots with BLAKE2b proof of work).

Upstream works against a Knots-BLAKE2b node unchanged, and that is the
problem: it would happily join the real-Bitcoin (SHA-256) JoinMarket, sign
replayable transactions and trust whatever node it is pointed at. This build
closes those holes and is **BLAKE2b-only**: it cannot be used on the SHA-256 chain.

## What changes and why

| Area | Upstream 0.44.1 | This build | Why |
|---|---|---|---|
| Wire network | Handshakes send `"network": "mainnet"` | Send and require `"xbt"` (`"xbt-regtest"`, `"xbt-testnet"`, `"xbt-signet"` on test networks). Directories, peers (directory-relayed and direct onion connections) and directory replies with any other value are refused. | The handshake network is the only thing separating markets. Without this an XBT wallet joins the Bitcoin market (and vice versa). |
| Default directories | 8 hardcoded mainnet onions, 3 signet | None. Maker and taker refuse to start: *"No directory servers configured… set directory_servers to XBT directories"*. | The defaults are real-Bitcoin directories. |
| Network identity | `network` (protocol) and `bitcoin_network` (addresses) may differ; `jm-wallet` derives from the former, maker/taker from the latter | They must be equal (checked in `WalletConfig` and CLI backend resolution), so every component derives the same keys. Addresses stay mainnet style: `bc1…`, `m/84'/0'/…`. | Consistent wallets across `jm-wallet`, `jm-maker`, `jm-taker`; XBT shares Bitcoin's address formats. |
| Chain check | None | Before its first RPC call the descriptor-wallet backend requires `difficulty_blake2b` in `getblockchaininfo` and `header_version >= 2` in `getblockheader(tip)`. Anything else raises `XBTChainError` on every call (fail closed). | Pointing the wallet at a SHA-256 node (or a BLAKE2b node before the fork) must not work. |
| Backends | `descriptor_wallet`, `neutrino` | `descriptor_wallet` only (CLIs and the jmwalletd backend factory refuse `neutrino`) | Neutrino cannot check chain identity, cannot look up foreign inputs, and its fee sources are SHA-256 explorers. |
| Fee sources | Neutrino fee estimates from mempool.space / blockstream onions + clearnet | No default external fee sources. Fees come from the node's `estimatesmartfee`; when it has no estimate the 1 sat/vB fallback is logged explicitly. | SHA-256 mempool fees say nothing about the BLAKE2b mempool, and the requests leak. |
| Signatures | BIP-143 `SIGHASH_ALL` (0x01) | Every input this code signs (taker, maker, `jm-wallet send`, PSBT signing, hot fidelity-bond spends) uses the **unified sighash 0x21** (`SIGHASH_UNIFIED \| SIGHASH_ALL`). Verification of counterparties' signatures accepts **only** 0x21; a plain 0x01 signature is rejected, so no replayable input can enter the CoinJoin. | A 0x21 signature is valid only on the BLAKE2b chain, so the transaction cannot be replayed on the SHA-256 chain. |
| Maker input lookup | Looking up other participants' inputs is best effort (only for the fee-floor check) | The maker looks up the amount and scriptPubKey of **every** input (own wallet, then `gettxout` on its own node) and refuses to sign if any lookup fails. | The unified sighash commits to all inputs' amounts and scripts; signing over values not checked on our own node would be signing blind. |

### Unified sighash

Implemented in `jmwallet/src/jmwallet/wallet/signing.py`
(`unified_sighash_message`, `compute_sighash_unified`), ported from Knots'
`doc/unified-sighash.md` (v29.4.1) via Kilowallet's `TxBuilder.unifiedMessage`.
Script type 1 (segwit v0) is used for both P2WPKH (scriptCode = P2PKH script of
the key hash) and P2WSH (scriptCode = witness script; fidelity bonds). The
message commits to every input's outpoint, amount, scriptPubKey and sequence
and ends in the BIP-340 tagged hash `"UnifiedSighash"`.

It is verified:

* byte for byte against all 142 script-type-0/1 vectors of Knots'
  `unified_sighash.json` (`jmwallet/tests/test_unified_sighash.py`,
  `jmwallet/tests/data/unified_sighash_type01.tsv`);
* against a Knots-BLAKE2b regtest node (`scripts/xbt/regtest_unified_check.py`):
  a P2WPKH + P2WSH (CLTV freeze script) spend signed with 0x21 is accepted by
  `testmempoolaccept` and mined; the same signature with the byte changed to
  0x01, or a signature committing to a wrong amount for the *other* input, is
  rejected.

## Configuration for the BLAKE2b chain

`~/.joinmarket-ng/config.toml` (or `$JOINMARKET_DATA_DIR/config.toml`):

```toml
[bitcoin]
backend_type = "descriptor_wallet"          # the only supported backend
rpc_url = "http://127.0.0.1:8332"           # your Bitcoin Knots BLAKE2b node
rpc_user = "youruser"
rpc_password = "yourpassword"

[network_config]
network = "mainnet"                         # = BTC on BLAKE2b; announces "xbt" on the wire
# bitcoin_network, if set, must also be "mainnet"
directory_servers = [                       # REQUIRED: BLAKE2b directories only
  "f3tfzgk5ilwfapx427yx5ckeh7ptuvskfxnfnicfo747jyq5mgzdtvad.onion:5222",
  "xgn4ctdotf6w5tnnqg6revvfyzgxkthbzy25zqxyowhv2cmtuqegwuyd.onion:5222",
  "ftow7ou2tnxuiowxtva4elpuebzk2vq5cbvj4gqdnbzx6wy2x7awekid.onion:5222",
  "xusgpbydxlylfyssresdvkqubiycknkpfq7comz6waw3tlizuwjo2uyd.onion:5222",
]

[tor]
socks_host = "127.0.0.1"
socks_port = 9050
# control_enabled = true                    # makers: Tor control for the onion service
# control_port = 9051

[taker]
# fee_rate = 2.0                            # optional: fixed sat/vB instead of estimatesmartfee
```

Running a BLAKE2b directory: `jm-directory-server` with `network = "mainnet"`
answers only `"xbt"` handshakes. There is no built-in list in the code; the
Docker image (`xbt-docker/`) defaults to four BLAKE2b directories:
ours, `f3tfzgk5ilwfapx427yx5ckeh7ptuvskfxnfnicfo747jyq5mgzdtvad.onion:5222`, and three run by trusted operators,
`xgn4ctdotf6w5tnnqg6revvfyzgxkthbzy25zqxyowhv2cmtuqegwuyd.onion:5222`,
`ftow7ou2tnxuiowxtva4elpuebzk2vq5cbvj4gqdnbzx6wy2x7awekid.onion:5222` and
`xusgpbydxlylfyssresdvkqubiycknkpfq7comz6waw3tlizuwjo2uyd.onion:5222`
(each one's nick-auth directory id: its own `host:port`). A maker and a taker
only see each other on a directory they both use, so a maker should announce
on all four; a taker that lists all four still works if one is down. The image also makes takers use only makers with a
fidelity bond: `bondless_makers_allowance = 0`, which in this build removes
every bondless offer before selection (no fallback; the CoinJoin fails with
"Not enough makers with a fidelity bond"), plus
`bondless_require_zero_fee = true` and `minimum_makers = 1`.

`minimum_makers` defaults to 1 in this build (upstream uses 4), so CoinJoins can
start while the BLAKE2b market has only one or two makers. The cost: with a single
maker, that maker knows which input goes with which output, so the privacy is only
against outside observers. Raise it (`[taker] minimum_makers`, or the taker's
`--counterparties`) as more makers with a fidelity bond join. A maker still needs a
fidelity bond to be chosen.

The number of makers a taker asks for (Jam's "collaborators", 8-10 by default; the
taker's `--counterparties`) is now a wish, not a requirement: with fewer offers in
the orderbook the CoinJoin goes on with the makers there are, as long as there are
at least `minimum_makers` (upstream fails with "Not enough offers"). The log says
"Asked for N makers but only M offers are available".

Asking for exactly 1 maker also works through jmwalletd (Jam's Send page offers 1 when
`minimum_makers` is 1): from 0.43.0-xbt5 `POST /taker/coinjoin` accepts
`counterparties = 1` (upstream and earlier xbt builds required at least 2 and failed with
"counterparties: Input should be greater than or equal to 2"). This matters when only
one maker's limits cover the amount.

### Funding a fidelity bond

Upstream Jam funds a bond only from a CoinJoin output (`cj-out`), so the public bond
does not point back to where the coins came from. On BLAKE2b there are no CoinJoins
without makers and no makers without a bond, so JoinBlaket's Jam (from
v2.0.0-beta.4-xbt5) accepts any coin that is not frozen and warns when a chosen coin is
not a CoinJoin output. Prefer coins that do not identify you.

### Fee settings and the bond's fee

Jam's fee limits (Settings › Adjust fee limits) are kept in `<data_dir>/xbt-policy.json`
and survive restarts and wallet locks (upstream keeps them in memory only). Creating a
fidelity bond takes an optional mining fee in sat/vB; empty means the configured policy
(your node's estimate).

### Telegram notices for makers

The maker tells a Telegram bot when someone takes an offer, when a CoinJoin is done
and when it loses the directories (the upstream Apprise notifications). Three ways to
set it, all with a bot token from @BotFather and the chat id:

* Jam (Umbrel, StartOS, Docker, native): Settings › Telegram notices. Save, then "Send a
  test". The token is kept in `<data_dir>/telegram.env` (mode 600), loaded again when
  jmwalletd starts, and never shown again; "Turn off" deletes it.
* Docker / Linux: `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in the environment,
  or the same two lines in `/data/telegram.env`.
* Any Apprise URL: `NOTIFICATIONS__URLS='["tgram://TOKEN/CHAT"]'` and
  `NOTIFICATIONS__ENABLED=true` (this wins over the two variables above).

### Upstream 0.45.0 (0.45.0-xbt1)

Upstream 0.45.0 merged into `xbt` (a merge, as with 0.44.1). Upstream's release was
still waiting for its second signature when this one was made; m0wer's signature
over the 0.45.0 manifest (commit `40744ec2`) was checked against the key in the
project's `signatures/trusted-keys.txt`. Nothing changes for BLAKE2b: no new
dependencies (only newer versions), no new outside services by default, and the
signing code (`0x21`) is untouched. All of JoinBlaket's own changes carry over as
they were (one maker is enough, makers only with a bond, the four directories,
the RPC filter, Telegram notices, Earn auto-resume, the jar 0 switch, the largest
CoinJoin, failure codes). What upstream brings:

* Directory servers: a peer can no longer hold large amounts of unparsed input in
  memory, concurrent peer-list requests and rate-limited messages are cheap to
  refuse, a few busy peers cannot starve other makers' offers, and malformed
  MOTDs are dropped.
* Makers: bounded memory for rate limiting, direct connections kept for takers at
  the socket limit, fee floors checked against the estimated signed size of the
  real transaction (the `0x21` signature is the same size as `0x01`), and a
  restarted taker may retry with the same PoDLE commitment.
* Takers: a destination address of another network is refused before any maker
  is contacted (with `bitcoin_network` equal to `network`, as this build
  requires), self-broadcast when makers accept the broadcast but the transaction
  never shows, no "Not connected" failure when a directory drops mid-round,
  unresponsive makers are skipped for the current run only, and the CLI can pick
  makers by hand (`jm-taker coinjoin --maker`, `--select-makers`).
* Logs: the CoinJoin destination, account descriptors and mnemonic words are no
  longer printed.
* The orderbook watcher ignores unauthenticated private offers and bounds its
  requests and refreshes.

Checked on the BLAKE2b regtest lab: CoinJoins from the CLI and through jmwalletd
(Jam's path), all inputs signed `0x21`, bonds verified on our own node; and mixed
rounds with two 0.44.1-xbt7 makers and two 0.45.0 makers, with a 0.45.0 taker and
a 0.44.1-xbt7 taker, through a 0.44.1-xbt7 directory and through a 0.45.0 one:
every round with the four makers. Nothing needs updating at the same time.

Note: since 0.45.0, a maker whose offer changed re-announces it after a random
delay of up to ten minutes (privacy). A taker that asks for more than a maker can
still fill in that window gets one maker fewer; `minimum_makers = 1` lets the
CoinJoin go on with the rest.

### Coin control across jars, change to Apricot at the address shown (0.45.0-xbt6)

Jam v2.0.0-beta.4-xbt19 plus an engine change (`xbt_multi_jar_change_address`
in `/jam/api/v0/features`; Jam asks for the address only then). Checked on the
BLAKE2b regtest lab with real sends from Jam.

* **Coin control across jars** (Jam only). With "Combine coins from several
  jars", "Select UTXOs" lists the coins of every chosen jar, grouped by jar;
  the send spends exactly the coins picked there (`input_utxos`, as the
  multi-jar send of 0.45.0-xbt4 already took), nothing is frozen or
  unfrozen. Frozen coins, fidelity bonds and coins without enough
  confirmations cannot be picked (the engine refuses them anyway). Default:
  every eligible coin of the chosen jars. Sweep sends exactly the picked
  coins minus the fee, without change.
* **Change to Apricot (jar 0)** whenever the inputs come from two or more
  jars, whatever the source jar, at an address the user sees before
  confirming:
  * `GET /api/v1/wallet/{name}/xbt/multi-jar-change-address` returns the next
    change address of jar 0, durably reserved; while it stays unused, asking
    again in the same wallet session returns the same address (opening the
    Send page many times does not leave a gap of skipped addresses);
  * `POST taker/direct-send` and `POST taker/coinjoin` take `change_address`
    (with `multi_jar` and inputs of at least two jars): the transaction pays
    the change to exactly that address, or the request is refused (an address
    of another jar or branch, not of this wallet, already used on chain or
    already shared in a CoinJoin). A CoinJoin checks it before contacting any
    maker and uses it on every build of the round; `mixdepth` (the lowest jar
    of the inputs) still picks the next jar for an `INTERNAL` destination;
  * `POST /api/v1/wallet/{name}/xbt/multi-jar-send-preview` builds and signs
    the direct send without broadcasting it and reports fee, change amount
    (at the base fee rate: the real send may randomize the rate up to
    `tx_fee_factor` above, so the change can be slightly smaller) and the
    change address; Jam shows it in the confirmation.
  Coins of one jar keep the change in that jar. Without `change_address` a
  multi-jar send behaves as in 0.45.0-xbt5 (change to `mixdepth`), so an
  older Jam keeps working; an older engine ignores the field. Inputs keep the
  multi-jar rules (never bonds, frozen, unconfirmed or in-flight coins) and
  unified sighash 0x21.

### All jars together for the maker, CoinJoin with coins of several jars (0.45.0-xbt5)

Jam v2.0.0-beta.4-xbt18 plus an engine change (`xbt_maker_all_jars`,
`xbt_multi_jar_coinjoin` in `/jam/api/v0/features`; Jam shows the new options
only then).

* **Maker: use all jars together** (opt-in, `maker.merge_all_mixdepths`,
  off by default; Earn's switch "Use all jars together (bigger offers, less
  privacy for you)"). Upstream fills every CoinJoin from one jar, so the
  offer is capped by the largest jar. With the switch the eligible coins of
  all jars form one pool:
  * eligible = the automatic CoinJoin rules: never frozen, never a fidelity
    bond (locked or expired), `min_confirmations`, not reserved by an
    in-flight round. The jar 0 deposit rule does not apply (the mode implies
    `allow_mixdepth_zero_merge`: keeping jar 0 deposits apart means nothing
    once all jars are spent together);
  * offer = what the `maker.all_mixdepths_max_inputs` (default 10, at most 15
    = the taker's default `max_maker_utxos`) largest eligible coins add up to;
  * a fill one jar can fund uses the usual one-jar selection (identical to
    the mode off); otherwise the fewest jars (largest balances first), then
    the fewest coins of those jars, the last coin being the smallest that
    still covers the amount;
  * change goes to the jar that contributed most (lowest index on a tie), the
    CoinJoin output to the next jar, as upstream does with its single jar.
  It links the maker's own coins of different jars publicly (the jars stop
  separating anything); the takers' privacy is unaffected. The wire protocol
  does not change: takers and directories see a larger offer and sometimes
  more inputs (any taker, old or new, works). Kept by jmwalletd in
  `<data_dir>/xbt-maker-all-jars.json` (mode 600) through `GET`/`POST
  /api/v1/xbt/maker-all-jars`, read when Earn starts (a change while Earn runs
  applies at the next start); the `GET` gives the offer with one jar and with
  all jars. Re-announcement after a balance change keeps 0.45's privacy delay
  (`offer_reannounce_delay_max`, up to 600 s).
* **Taker: CoinJoin with coins of several jars** (opt-in per send).
  `POST /taker/coinjoin` and `GET /taker/max-coinjoin` take `multi_jar` like
  the direct send of 0.45.0-xbt4: `input_utxos` may come from several jars,
  each unfrozen, with `taker_utxo_age` confirmations, not in flight and never
  a bond; one must be large enough for the PoDLE commitment (explicit inputs
  are never expanded). `mixdepth` is the change jar (Jam sends the lowest jar
  of the inputs) and an `INTERNAL` destination is the next jar. The taker's
  inputs of those jars get linked; the equal-amount output keeps the
  CoinJoin's privacy. Makers see nothing new.

### A fourth directory (0.44.1-xbt7)

* The image now lists four BLAKE2b directories: ours, the two run by trusted
  operators since 0.43.0-xbt9, and
  `xusgpbydxlylfyssresdvkqubiycknkpfq7comz6waw3tlizuwjo2uyd.onion:5222`, run
  by a community member. Its nick-auth directory id is its own `host:port`, as
  for the others, so `require_verified` accepts it. A maker and a taker only
  see each other on a directory they share: makers should announce on all
  four. Only defaults and docs changed; no code changed.

### A new maker shows with its bond at once, cj-out shown once (0.44.1-xbt6)

* A maker's public offer carries no fidelity bond proof (the proof is signed
  for one recipient), so the orderbook watcher learns the bond from the
  maker's reply to `!orderbook`, which it sends when it sees a new peer. That
  request waited up to 60 s after the previous one (since 0.44.1-xbt2 it is
  deferred, not dropped). A new peer that announces an offer is now asked
  with a 15 s window instead, above the makers' own limit of one `!orderbook`
  answer per requester every 10 s, so a maker that just started shows with
  its bond within seconds. Other new peers (takers) keep the 60 s window.
* Jam: the Jar UTXO list showed `cj-out` twice when a coin's label (rebuilt
  from the history right after the first sync) equals its address status; it
  is shown once ([#2](https://github.com/Kilombino/joinblaket/issues/2)).

### Combining jar 0 deposits (0.44.1-xbt5)

Upstream lets a CoinJoin use only **one deposit** from jar 0 (Apricot,
mixdepth 0): a coin that did not come out of a CoinJoin there is never
combined with another, so nobody can link two of your deposits. For a maker
whose money sits in Apricot as several deposits, the offer is therefore only
as big as the largest one. The Earn page now has a switch, **Allow combining
jar 0 (Apricot) deposits in one CoinJoin**, off by default
(`maker.allow_mixdepth_zero_merge`):

* On, the offer can use all of Apricot, but a large CoinJoin may combine
  several of your deposits in one transaction, and anyone can then see they
  have the same owner. The safer way is to move deposits to other jars with
  CoinJoins first (sweep).
* Off, when the rule noticeably lowers the offer, the page shows both
  amounts (the offer's maximum and what Apricot holds), computed with the
  maker's own balance calls.
* It is read when Earn starts: a change made while Earn runs applies the
  next time it starts, and the page says so. The taker is not affected.
* Kept by jmwalletd in `<data_dir>/xbt-maker-md0.json` (mode 600) through
  `GET`/`POST /api/v1/xbt/maker-md0` (logged in); with no file, the
  configured `maker.allow_mixdepth_zero_merge` applies.

### Sweeps that follow coin control, several jars in one direct send (0.45.0-xbt4)

Jam v2.0.0-beta.4-xbt17 plus one engine change (`multi_jar`).

* **Sweep follows the freeze state.** Upstream Jam pins the jar's coins
  (`input_utxos`) and the amount when "Sweep" is clicked. Freezing coins
  afterwards ("Select UTXOs", jar details) left the old total on screen and
  the engine refused the send ("Input UTXO … is frozen"); unfreezing them
  silently swept less. Now the amount and the pinned coins follow every
  change: the unfrozen coins of the jar, never a fidelity bond, the amount
  being exactly their sum. The confirmation lists "Coins spent (N)" (outpoint,
  address, value); a coin frozen or spent while it is open is marked and
  Confirm is disabled. The Send page says how many coins of the jar are
  frozen and that they stay frozen; the toast after "Select UTXOs" says the
  selected coins stay spendable and the others are frozen.
* **Direct send with coins of several jars** (off by default, only without
  CoinJoin). `POST /taker/direct-send` takes `"multi_jar": true`: then
  `input_utxos` may come from several mixdepths. Each input must belong to the
  wallet, be unfrozen, confirmed, not reserved by an in-flight CoinJoin and
  never a fidelity bond (locked or expired); there is no fallback. `mixdepth`
  is the jar that gets the change and must hold one of the inputs (Jam sends
  the lowest jar of the inputs); amount `0` sweeps exactly the listed coins.
  The engine advertises it as `xbt_multi_jar_direct_send` in
  `/jam/api/v0/features` and Jam shows "Combine coins from several jars" only
  then, with a warning: a transaction with coins of several jars shows
  publicly that they belong to the same owner. Older Jam never sends the
  field; an older engine ignores it and still refuses inputs outside
  `mixdepth`.
* **Earn: "How does Earn use my jars?"**, a short collapsed explanation (one
  jar per CoinJoin, offer up to the biggest jar, output to the next jar,
  change and fee stay, jars never merged, the jar 0 switch).

### Sending to the source jar, grouped amounts (0.45.0-xbt3)

Jam-only release (v2.0.0-beta.4-xbt16); the engine is the same as 0.45.0-xbt2.

* **An address of the jar you send from no longer blocks the send.** Upstream
  Jam refuses it ("This address is from the source jar…"). Now it is an amber
  warning under the recipient that explains the privacy cost (the coins spent
  and the new coin stay in the same jar and can be linked later), and the
  confirmation dialog says so too. Useful to consolidate coins inside one jar.
  The engine never refused such a send: checked on the BLAKE2b regtest lab
  from the Jam page, a direct send and a CoinJoin from jar 0 to a fresh jar 0
  address both went through (CoinJoin inputs `0x21`), with the new coin in
  jar 0.
* **The amount field shows thousands separators while typing** (`1,000,000`),
  in the browser's locale like every amount Jam shows. The value sent is the
  same plain number of sats. Pasting `1,000,000` or `1 000 000` works; anything
  that is not a whole number of sats (`0.5`, also where `.` groups thousands)
  stays as typed and is refused as an invalid amount.
* The Community **Discord** link in Settings is now the invite
  `https://discord.gg/3pCWECn8k` (Telegram unchanged).

### Combining jar 0 deposits in a send (0.45.0-xbt2)

The same one-deposit rule limits a collaborative send (taker CoinJoin) from
jar 0: `taker/max-coinjoin` reports `limited_by: md0_no_merge` and a larger
CoinJoin fails with that code. Jam now offers **Combine these coins anyway**
under that limit, unticked, with a privacy warning. Ticked, the CoinJoin
spends **exactly all the selected coins** of jar 0 together (the unfrozen
ones, bonds never), even for a small amount, so it also consolidates them;
the change goes back to jar 0 as in any CoinJoin.

* It uses upstream's explicit inputs: `POST taker/coinjoin` with
  `input_utxos` (no mixdepth-0 rule there, no input added or dropped).
* `GET .../taker/max-coinjoin` takes the same `input_utxos` (repeated
  `txid:vout`) and then answers for exactly those inputs (their sum, the
  PoDLE rule on the largest, fees for all of them) with `input_count` set.
  The inputs are checked with the taker's explicit-input rules: this jar,
  unfrozen, `taker_utxo_age` confirmations, not in another round, and never a
  fidelity bond, locked or expired (spending an expired bond keeps its own
  flow). Anything else is a 400 with the reason.
* Nothing changes for makers or directories. Without `input_utxos` both
  endpoints answer as before. An older engine ignores the new query
  parameter (no `input_count`), and Jam then keeps the usual jar 0 limit.
* Jam (v2.0.0-beta.4-xbt15) says it in the confirmation dialog too and lists
  the coins. Checked on the BLAKE2b regtest lab with a 0.45.0-xbt1 maker:
  three 300,000-sat deposits in jar 0, a 100,000-sat CoinJoin with the box
  spent all three, all inputs `0x21`, the change back in jar 0, the bond
  untouched; without the box the same jar still refuses 350,000 sats with
  `md0_no_merge`.

Also in Jam v2.0.0-beta.4-xbt15: in **Select UTXOs** (Send page), the
**Details** button of a coin closed the dialog instead of opening the coin's
details (it submitted the dialog's form). Upstream Jam has the same bug.

### A switch for Earn auto-resume (0.44.1-xbt4)

The Earn page has a switch, **Resume Earn automatically after a restart**, on by
default, usable with Earn stopped or running. On: the 0.44.1-xbt3 behaviour
below. Off: as upstream, Earn is not started again after a restart and a failed
maker is not retried; the saved offer is kept, so turning the switch back on
works at the next restart. The setting is kept by jmwalletd in
`<data_dir>/xbt-maker-resume.json` (mode 600), read and set with
`GET`/`POST /api/v1/xbt/maker-resume` (`{"enabled": true|false}`, logged in).

### Earn stays on (0.44.1-xbt3)

* **Earn comes back after a restart.** Starting Earn saves the wallet name and
  the offer (type, minimum size, fees) in `<data_dir>/xbt-maker-wanted.json`
  (mode 600; never a password or the seed). Only Stop removes it: locking the
  wallet, restarting the container or the box, or a crash keep it. After a
  restart the maker starts again by itself when that wallet is unlocked, once
  the wallet sync is done (so the fidelity bond is found), and Jam's Earn page
  says it was turned back on. JoinBlaket cannot unlock the wallet on its own:
  the password is never stored, so open Jam once after a restart.
* **A failed maker is retried.** If the maker stops with an error while the
  wallet stays unlocked and nobody pressed Stop, it starts again after 30 s,
  then 1, 2, 4, 8 and every 10 minutes (logged as `Earn: starting the maker
  again`). Meanwhile Earn counts as on, and Stop works.
* **Stop asks first.** Stop on the Earn page opens a confirmation, so a stray
  tap on a phone no longer withdraws the offer. Stop is also reachable while
  the maker is still starting.
* **Show logs works.** Jam asks `/jam/api/v0/features` before it enables
  Settings › Show logs, and reads `/jam/api/v0/log/jmwalletd_stdout.log`.
  jmwalletd now serves both (the log is the same in-memory buffer as
  `/api/v1/logs`, behind the same login; any other file name is a 404).

### Fixes from StartOS logs (0.44.1-xbt2)

* **A maker's bond shows at once.** A maker's public offer carries no fidelity
  bond proof (the proof is signed for one recipient), so the orderbook watcher
  gets it by sending `!orderbook` when it sees a new maker. That request was
  rate-limited to one a minute and *dropped* inside the window: a maker that
  started less than a minute after the watcher (StartOS/Umbrel/Docker start
  Earn right after the container) stayed in Jam's order book with bond value 0
  until the 30-minute refresh, or until Earn was restarted. Now the request is
  deferred to the end of the window instead (jmcore `directory_client.py`; the
  same in 0.43 and upstream 0.44.1).
* **No more `DENIED listunspent` in the log.** The watcher's bond check asks
  `gettxout` only (it has no wallet; the first lookup in the default wallet
  name was denied by the RPC filter once per bond, every 30 s).

### Upstream 0.44.1 (0.44.1-xbt1)

Upstream 0.44.0 + 0.44.1 merged into `xbt` (a merge, not a rebase: the XBT
patch keeps its history). Nothing changes for BLAKE2b; all of it applies as is:

* Makers refuse a CoinJoin whose `nLockTime` is more than 6 blocks past their
  node's tip, and inputs with a BIP68 relative locktime. Takers drop makers that
  declare inputs from the taker's own wallet, or whose change address equals their
  CoinJoin address, and handle key-only `!pubkey` replies more carefully
  (`bare_pubkey_policy`; JoinBlaket makers always send the extended reply).
* The orderbook watcher verifies bonds on `bitcoin_network` and caps bond lookups
  per update. In this build `bitcoin_network` must equal `network`, so bonds are
  still derived as `bc1`/`bcrt1` P2WSH and looked up with `gettxout` on your own
  BLAKE2b node; there is still no mempool or Neutrino fallback.
* jmwalletd: `POST /taker/coinjoin` returns `{"run_id": …}` and `GET /taker/status`
  reports the same `run_id` (next to JoinBlaket's `error_code`/`error_params`);
  confirmed CoinJoins are recorded in the wallet history.
* Bounded memory for message deduplication and peer lists, linear-time PSBT
  parsing, private Tor hidden-service keys; image base pins updated as upstream.

### Directories reached at start, on Telegram (0.43.0-xbt11)

With Telegram notices on (and `notify_startup`, the default), the maker and the
orderbook watcher send "Directories — Connected: X/N" after their first directory
connections: how many of the N configured directories they reached (the startup
notice is sent before connecting, so it cannot say). Info when all were reached, a
warning otherwise.

Jam (v2.0.0-beta.4-xbt10), maker liquidity warning in the send form:

* It no longer disappears when the first orderbook request fails (for example right
  after an update, while the orderbook watcher is still starting): it retries, and
  refreshes the orderbook while the send is a CoinJoin.
* With fewer bonded makers than collaborators it says the CoinJoin will use at most
  those makers (the taker goes on with fewer, down to `minimum_makers`) and checks the
  amount against what they can fill. With no bonded maker it says the CoinJoin cannot
  be done.

### The largest CoinJoin the makers can fill (0.43.0-xbt10)

In a CoinJoin every maker adds an output the same size as the taker's, so each chosen
maker has to cover the whole amount alone: liquidity does not add up across makers.
Jam (v2.0.0-beta.4-xbt9) says so. No backend change.

* Orderbook: next to total liquidity, "Max CoinJoin now: 1 maker X · 2 makers Y ·
  3 makers Z", the largest amount that many different makers can all take (respecting
  each offer's minimum size). Only makers with a fidelity bond count, since takers run
  with `bondless_makers_allowance = 0`; "—" when there are fewer bonded makers.
* Send (collaborative): warns before a CoinJoin bigger than the chosen number of makers
  can cover, says what fits now and suggests how to split it into several CoinJoins or
  use the scheduler; also warns when there are fewer bonded makers than collaborators.
  Warning only (the orderbook may be a little stale); no orderbook, no warning.

### A second fidelity bond next to the first (0.43.0-xbt8)

Jam (v2.0.0-beta.4-xbt8) shows "Create Fidelity Bond" in Earn also when the wallet
already has a bond (upstream only in developer mode), with a note: bonds do not add up,
the maker advertises only the one with the highest value, so another bond only helps if
it is worth more (bigger, or locked longer). Useful to lock more, or a later date,
before the first one expires. No backend change.

* Enabled only with the maker stopped and no CoinJoin running (same rule as the first
  bond; the button follows the session poll, so it can take a few seconds to switch).
* The date picker does not offer the month of an existing bond (one timelocked address
  per month).
* Existing bonds are never inputs: the coin list only offers ordinary, unfrozen coins,
  and an expired bond is not offered either (it is spent with "Unlock funds" or "Renew").

### Why a CoinJoin failed, and the most one CoinJoin can send (0.43.0-xbt7)

Jar (mixdepth) 0 never combines coins that did not come from a CoinJoin in one
CoinJoin (upstream privacy rule: it would link your deposits). One CoinJoin from jar 0
can therefore spend at most the largest single such coin, minus fees. Upstream only
logged the refusal, and appended "CoinJoin requires UTXOs with at least 5
confirmation(s)" even when waiting would change nothing.

* The taker adds that confirmations hint only when confirmations are the cause (the
  same selection succeeds once young coins count).
* `GET /api/v1/wallet/{w}/taker/status` adds `error_code` and `error_params` next to
  `error`: `md0_no_merge`, `insufficient_funds`, `unconfirmed_funds`,
  `no_eligible_utxos`, `podle_utxo_too_small`, `not_enough_offers`,
  `not_enough_makers`, or `other` (amounts in sats; `confirmations_hint` says whether
  waiting helps). Cleared when a new CoinJoin starts.
* `GET /api/v1/wallet/{w}/taker/max-coinjoin?mixdepth=N&counterparties=K[&txfee=F]`
  returns the largest amount one CoinJoin can send from that jar, from the taker's own
  rules (`WalletService.max_selectable_amount`, which shares its filters with
  `select_utxos`, plus the PoDLE size rule): `max_selectable` (above it the taker always
  refuses) and `max_sendable` (also leaves room for the mining fee at the upper end of
  the fee randomization, and for the makers' fees within your fee limits).
* Jam (v2.0.0-beta.4-xbt7) shows the reason on screen, translated, when a collaborative
  send fails, and under the amount "Max in one CoinJoin from this jar", blocking amounts
  above `max_selectable` (send less, or consolidate first by sending the coins to
  yourself without CoinJoin) and warning between the two values.

Regtest/local testing (no Tor) uses `network = "regtest"`,
`allow_clearnet_connections = true`, `directory_servers = ["127.0.0.1:PORT"]`
and `[tor] control_enabled = false`; see "How this was tested".

## RPC filter (0.43.0-xbt6)

JoinBlaket never holds the node's RPC credentials any more. Jam, jmwalletd, the
maker, the taker and the orderbook watcher talk to the network (Tor, the
directory, counterparties); if one of them were compromised, full RPC access
would expose the whole node: every RPC and every other app's wallets. A small
JSON-RPC proxy, `xbt-docker/rpc_filter.py` (Python standard library only),
holds the node's credentials instead and forwards only:

| Kind | Methods | Where |
|---|---|---|
| node | `getblockchaininfo` `getblockhash` `getblockheader` `getrawtransaction` `gettxout` `gettxspendingprevout` `getmempoolinfo` `estimatesmartfee` `testmempoolaccept` `sendrawtransaction` `getdescriptorinfo` | `/` (or a JoinBlaket wallet path) |
| wallet | `getwalletinfo` `importdescriptors` `listdescriptors` `getaddressinfo` `listunspent` `listlockunspent` `listsinceblock` `gettransaction` `getreceivedbyaddress` `rescanblockchain` | only `/wallet/jm_<8 hex>_<network>` |
| wallet admin | `createwallet` `loadwallet` `unloadwallet` | only with a `jm_<8 hex>_<network>` name |
| wallet lists | `listwallets` `listwalletdir` | answered with JoinBlaket wallets only |

Everything else (and any other wallet path, and wallet RPCs on `/`, where the
node would use its default wallet) gets JSON-RPC error -32601 "method not
allowed"; in a batch each denied call gets its own error and the allowed ones
still run. Denied calls are logged by method name only, never with params.
Clients authenticate with the filter's own random credentials.

How the list was made: the filter has a record mode that forwards everything
and writes each (method, scope) once. In the regtest lab every flow was driven
through jmwalletd's API (what Jam calls), with the orderbook watcher and a
maker started from a second jmwalletd: wallet create/lock/unlock, recover,
rescan, receive, display/utxos/history, freeze/unfreeze (single and batch),
config get/set, watch-export, direct send, sweep, fidelity bond address and
funding, maker start/stop with its bond, orderbook, a CoinJoin with
`counterparties = 1`, the tumbler (plan/start/stop) and, with the node's and
jmwalletd's clocks moved past the locktime, the bond spend ("Unlock funds").
That gave 21 methods. Five more are kept for code paths in the image no Jam
flow reached: `getaddressinfo` (wallet sync beyond the descriptor range, as a
batch), `gettxspendingprevout` (a send whose input is already spent in the
mempool), `testmempoolaccept` (`jm-wallet send`), `unloadwallet` and
`listwalletdir` (`jm-wallet` wallet deletion). The code also had
`getbalances` and `getnewaddress`, which nothing calls: not allowed. The same
flows then ran in enforce mode: all passed and nothing was denied except, on
purpose, the orderbook watcher's first bond lookup (`listunspent` on the
backend's default wallet name `jm_descriptor_wallet`, which JoinBlaket never
creates; it falls back to `gettxout`). Since 0.44.1-xbt2 the watcher asks
`gettxout` only, so a running JoinBlaket logs no DENIED line at all: one in
the log means something called outside the list. Telegram notices do not use
the node.

Where it runs:

* **Docker (one container)**: the image starts as root only to start the
  filter as user `jmrpc` (uid 1001), the only user that can read the node
  credentials (`/run/jm-xbt-rpc/node.cookie`, mode 0400), then runs Tor, the
  orderbook watcher and jmwalletd as `jm` (uid 1000) with `setpriv`, no
  capabilities and no new privileges. `BITCOIN_RPC_*` are passed as before;
  the entrypoint routes them through the filter. With a mounted node cookie
  (`BITCOIN_RPC_COOKIE`) the filter's copy follows the node's new cookie after
  a restart. Started with `--user 1000` the filter still filters, as the same
  user (a warning says it cannot hide the credentials then). If the filter
  stops, the container stops.
* **StartOS**: the filter is its own daemon in its own subcontainer, the only
  one that mounts the node's volume (for the cookie, read again when the node
  writes a new one). Jam's subcontainer gets the filter's URL and credentials
  only (new on every start); the copy of the node's cookie older versions kept
  in `/data` is deleted. Health check "RPC filter": one call through it.
* **Umbrel**: the filter is its own service (`rpcfilter`), which alone gets the
  `APP_BITCOIN_*` credentials; Jam's service reads the filter's credentials
  from a read-only mount. Docker health check: one call through it.

Fail closed: if the filter is down, Jam shows the node as unreachable.

## Known limitations

* **Interoperability**: by design this build cannot talk to upstream
  JoinMarket-NG, JoinMarket-clientserver/JAM or joinmarket-rs, and they cannot
  talk to it. Both sides must run an XBT build.
* **Neutrino** is unsupported (refused at startup); tests for it are skipped.
* **Cold-storage fidelity bonds** are out of scope: `jm-wallet spend-bond`,
  `scripts/sign_bond_psbt.py`, `scripts/sign_bond_mnemonic.py` and
  `scripts/finalize_bond_psbt.py` still build/verify BIP-143 0x01 signatures for
  hardware wallets. Such a spend is replayable on the SHA-256 chain if the bond
  UTXO predates the fork. Hot-wallet bond spends through `sign_input` (and
  `jm-wallet sign-psbt`) use 0x21. A PSBT that requests sighash 0x01 is refused
  by `jm-wallet sign-psbt`; one with no sighash field is signed with 0x21.
* **jmwalletd + Jam** (web UI, Jam `v2.0.0-beta.4` with a small XBT patch)
  were exercised end to end on regtest: wallet creation, receive, a 4-party
  CoinJoin started from Jam (every input signed 0x21,
  `xbt-test-logs/jam-ui-coinjoin-verify.log`) and starting/stopping the maker.
  `jmwalletd --data-dir X` now reads `X/config.toml` (upstream read
  `~/.joinmarket-ng/config.toml`). The jmwalletd unit-test fixtures were
  adapted (equal networks, explicit test directory); the suite passes.
  With the image defaults (bonded makers only) a Jam CoinJoin against 4
  makers holding wallet-derived bonds (P2WSH, locktime 2026-11) succeeded
  with every input 0x21, the same against 4 bondless makers was refused
  (`xbt-test-logs/docker-jam-bonds-only.log`), and a bond created from Jam
  (`timelock/new` + direct-send) was recognized and advertised.
  The tumbler was not exercised. Packaging: `PACKAGING-XBT.md`, image in
  `xbt-docker/`, user tutorial (Spanish) in `TUTORIAL-LINUX-ES.md`.
* **Fees**: with no external sources, a node without fee history falls back to
  1 sat/vB (logged as a warning). Set `fee_rate` explicitly if that matters.
* The chain check identifies a *BLAKE2b node past the fork*; it does not tell
  BTC mainnet from another BLAKE2b network (the usual `network`/`chain` setup
  applies, and the wire identifiers differ per network).
* Upstream docs, README and help texts still describe Bitcoin defaults.

## Reproducible image

`xbt-docker/build.sh` builds `ghcr.io/kilombino/jam-xbt:0.44.1-xbt7` from
`git archive` of this repository and of the Jam fork (committed files only),
with every input pinned (base image digest, Debian snapshot, Node.js sha256,
`pip --require-hashes`, `npm ci` integrity), `SOURCE_DATE_EPOCH` = the time
of the joinmarket-ng commit, file times clamped (`rewrite-timestamp=true`)
and no provenance/SBOM attestations. Two builds of the same commits give the
same digest:

```sh
cd joinmarket-ng                      # branch xbt; ../jam-xbt on branch xbt
OCI=/tmp/a.tar NO_CACHE=1 xbt-docker/build.sh ../jam-xbt
OCI=/tmp/b.tar NO_CACHE=1 xbt-docker/build.sh ../jam-xbt
# both end with the same "image digest: sha256:…"
# both architectures at once (needs QEMU/binfmt for arm64), as published:
PLATFORM=linux/amd64,linux/arm64 OCI=/tmp/multi.tar xbt-docker/build.sh ../jam-xbt
# compare with the registry (the digest of the tag's index):
docker buildx imagetools inspect ghcr.io/kilombino/jam-xbt:0.44.1-xbt7
```

Without `OCI` the image is loaded into Docker and `build.sh` prints its id
(the config digest); compare it with
`docker image inspect --format '{{.Id}}'` of the pulled image for the same
platform.

The container runs on an ordinary bridge network: only jmwalletd (28183,
API + Jam) listens on the container interface; Tor (SOCKS 28185, control
28186), the orderbook watcher (28184) and the maker's onion listener stay on
127.0.0.1 inside it. Publish `-p 127.0.0.1:28183:28183` and never use
`--network host`. Nick authentication defaults to `require_verified`.

## Verifying the build

```sh
git clone https://github.com/joinmarket-ng/joinmarket-ng.git && cd joinmarket-ng
git -c advice.detachedHead=false checkout 0.44.1
git rev-parse HEAD   # must print 3dc893bc5a9bb30ae63ffd42c40d7c3456313183
# (optionally verify the upstream release signatures as in install.sh)
git diff 0.44.1..v0.44.1-xbt7 # in this repository: the complete XBT patch
git log --oneline 0.44.1..v0.44.1-xbt7
```

The patch only touches the files listed by `git diff --stat 0.44.1..v0.44.1-xbt7`;
everything else is upstream byte for byte.

### How this was tested

0.43.0-xbt8 (tag `v0.43.0-xbt8`, the 0.41.0 patch rebased onto upstream 0.43.0):

* Unit tests, Python 3.14, upstream 0.43.0 pins:
  `pytest jmcore directory_server jmwallet maker taker orderbook_watcher jmwalletd tumbler -m "not docker"`
  8034 passed, 19 skipped; `pytest tests -m "not docker"` 1040 passed
  (`xbt-test-logs/0.43/`).
* Regtest end to end against Bitcoin Knots BLAKE2b (v29.5.knots20260508,
  BLAKE2b active from height 150): one `jm-directory-server`, four `jm-maker`
  each with a wallet-derived fidelity bond (P2WSH, locktime 2027-01) and one
  `jm-taker coinjoin` with `bondless_makers_allowance = 0`,
  `minimum_makers = 4`. The 5-input CoinJoin
  `6cd0a17f62690f0e5259244d50e1696b01219d65dec69c0eb9e0c070852f2d22` was mined
  with every input signed 0x21 (`xbt-test-logs/0.43/coinjoin-verify.log`).
  0.43.0-xbt2, same lab: ONE bonded maker and the taker with the new default
  `minimum_makers = 1` (`-n 1`); the CoinJoin completed and was broadcast via the
  maker, and the maker's notices (started, fill request, signed, in mempool)
  reached a local Apprise `json://` receiver. Run again asking for 9 makers
  (`-n 9`, as Jam does) with that one maker: it went on with 1 and completed.
  With one maker restarted without its bond the taker refused:
  "Not enough makers with a fidelity bond: found 3, need 4"
  (`bonded-only-refusal.log`). The handshake probe: the directory closes
  `"mainnet"`, `"regtest"` and `"xbt"` and accepts only `"xbt-regtest"`
  (`live-handshake-probe.log`).
  0.43.0-xbt5, same lab, the Jam path: jmwalletd with the taker's wallet recovered by
  API and `POST /api/v1/wallet/{w}/taker/coinjoin` with `counterparties = 1` against
  the one bonded maker: accepted (202), "Selected 1 makers from 1 offers", status
  `complete`, broadcast by the maker, a 2-input CoinJoin with both inputs signed 0x21,
  mined.
  0.43.0-xbt6, same lab copied: every JoinBlaket component pointed at the RPC
  filter (see "RPC filter"), first in record mode, then enforced: all flows passed,
  including a CoinJoin with 1 maker and a bond spend after its locktime.
  0.43.0-xbt7, same lab copied: a new wallet whose jar 0 held two deposits of
  300,000 sats. `taker/max-coinjoin` said `max_selectable` 300,000 (`md0_no_merge`);
  a CoinJoin of 450,000 ended `failed` with `error_code` `md0_no_merge` and no
  confirmations hint; one of 200,000 and one of exactly `max_sendable` with 1 maker
  completed, inputs signed 0x21.
  0.43.0-xbt8, same lab copied, Jam driven in a browser: a wallet with bonds for
  December 2026 and April 2027 created a third one for June 2027 from the wizard
  (button disabled while the maker ran and during a CoinJoin; April not offered; only
  the plain coin as input, old bonds untouched); Earn then advertised the June bond.
  With the node clock moved past December, a fourth bond (September 2027) was created
  next to the expired one, which was not offered as input even unfrozen; Earn
  advertised the September bond.

Upstream 0.42/0.43 changes checked against the patch: the new PSBT finalize
and broadcast path (`jm-wallet sign-psbt --broadcast`) verifies with the same
0x21-only check; the sweep fallback to expired bonds and the 2038+ locktime
fix go through `sign_input` (the unified message already uses a 5-byte
locktime); the bond-sibling exclusion in maker selection runs after the
bondless filter; no new default directories, fee sources or signing paths.
jmwalletd's backend factory, which never went through the CLI backend
resolution, now refuses `neutrino` as well.

0.41.0-xbt3:

* Unit tests: `pytest jmcore directory_server maker taker jmwallet -m "not docker"`
  (Python 3.12, dependencies installed with `pip --require-hashes` from the
  components' `requirements.txt`).
* Regtest end to end against Bitcoin Knots BLAKE2b (v29.4.2.knots20260508,
  BLAKE2b active): one `jm-directory-server`, three `jm-maker` yield
  generators and one `jm-taker coinjoin` (4 parties, 0.5 regtest coins each),
  all native, without Tor, each with a fresh wallet. The resulting transaction
  was mined; `scripts/xbt/verify_coinjoin_tx.py` checks that every input's
  witness signature ends in 0x21, the equal-amount outputs, and confirmation.
  A live handshake probe confirmed the directory refuses `"mainnet"`,
  `"regtest"` and `"xbt"` (wrong network) and accepts only `"xbt-regtest"`.
