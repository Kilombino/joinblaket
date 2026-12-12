<p align="center">
  <img src="media/joinblaket-logo.jpg" alt="JoinBlaket" width="260"/>
</p>

<h1 align="center">JoinBlaket</h1>

<p align="center"><strong>CoinJoin on Bitcoin (BLAKE2b)</strong> · <code>0.44.1-xbt7</code> · with the <a href="https://github.com/Kilombino/jam">Jam</a> web wallet</p>

JoinBlaket is JoinMarket-NG adapted to the Bitcoin (BLAKE2b) chain: a small, auditable patch on top of upstream (branch `xbt`). It only works on BLAKE2b and refuses to start against a node on the SHA-256 chain (Spamchain).

- **Network `"xbt"`** on the wire: SHA-256 (`"mainnet"`) directories and peers are rejected.
- **Unified sighash `0x21`** on every signature, and only `0x21` accepted from others: nothing you sign can be replayed on the SHA-256 chain.
- **Node check:** requires `difficulty_blake2b` and v2 headers before the first call (fails closed).
- **Four BLAKE2b directories**: ours, `f3tfzgk5ilwfapx427yx5ckeh7ptuvskfxnfnicfo747jyq5mgzdtvad.onion:5222`, and three run by trusted operators, `xgn4ctdotf6w5tnnqg6revvfyzgxkthbzy25zqxyowhv2cmtuqegwuyd.onion:5222`, `ftow7ou2tnxuiowxtva4elpuebzk2vq5cbvj4gqdnbzx6wy2x7awekid.onion:5222` and `xusgpbydxlylfyssresdvkqubiycknkpfq7comz6waw3tlizuwjo2uyd.onion:5222`, all with verified nick authentication. None built into the code. Makers and takers only see each other on a directory they share, so makers should announce on all four.
- **Fees** only from your node's `estimatesmartfee`. **Makers** only with a fidelity bond; a CoinJoin needs at least 1 (you can ask for more). **Backend** `descriptor_wallet` only (no Neutrino).

Install: StartOS (registry `https://registry.kilombino.com`), Umbrel (store `https://github.com/Kilombino/umbrel-store`), Docker image `ghcr.io/kilombino/jam-xbt:0.44.1-xbt7`, or native. Guide (Spanish): **[kilombino.com/joinblaket](https://kilombino.com/joinblaket/)** · details in [XBT.md](XBT.md) · tutorials [Linux](TUTORIAL-LINUX-ES.md), [StartOS](TUTORIAL-STARTOS-ES.md), [Umbrel](TUTORIAL-UMBREL-ES.md).

Run a second directory: **[directory-xbt/](directory-xbt/README.md)** ([español](directory-xbt/README-ES.md)), Docker image `ghcr.io/kilombino/joinblaket-directory:0.44.1-xbt1@sha256:d22285e66cb7bfc6bad0d35e0fadcc88390e51956df925baecdb1a2a8c954e1e` plus its own Tor onion, no ports to open.

The code, the packages and the image still use the names `joinmarket-ng` and `jam-xbt`. Use small amounts while the market is young.

Based on [joinmarket-ng/joinmarket-ng](https://github.com/joinmarket-ng/joinmarket-ng); its documentation is in [docs/](docs/). Licensed under MIT (see [LICENSE](LICENSE)).
