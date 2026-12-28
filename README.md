# Solana Validator Directory

Every Solana mainnet validator in one page: who runs it, where its stake comes from, what it charges, how it performs and how it votes.

**Live page: https://nagumo-dawnlabs.github.io/solana-validator-directory/**

Rebuilt every six hours by GitHub Actions from public data.

## What it shows

- **Operator type**: Institution, Project, Developer / OSS, Community, Independent, Private, with a one-line summary for the larger operators
- **Stake sources**: SFDP, the Foundation's Incentive Stake (non-SFDP delegations), stake pools, exchange and protocol LSTs, locked stake, with logos
- **Fees, client, version, data center and server provider**
- **Performance**: skip rate, vote success, uptime, slot time, sandwich rate, delegator APY
- **SFDP and readiness**: SFDP status and bonus epochs, stake excluding Foundation delegations, required-version compliance, VAT eligibility
- **Governance**: on-chain SGP votes cast by each validator
- **Changes**: what changed epoch to epoch over the last six epochs: validators joining and leaving, fee and client changes, delinquency, Foundation Incentive Stake starting and ending (relabelling between SFDP and Incentive Stake by StakeMap is not listed)
- **SFDP view**: how dependent each participant is on Foundation stake, by onboarding cohort, and whether stake from other sources is growing
- **Economics**: an estimate of which validators cover their costs, today and without Foundation stake, with adjustable assumptions
- **Governance summary**: turnout and choices by operator type
- **Operator groups**: validators that declare the same operator
- **Halt-risk checklist**: the largest single holder of stake by data center, provider, network, metro area, country, client and version
- **Contact details** published in validator-info

## How it is built

`build.py` fetches each source, joins everything by vote account and writes `site/`:

| Source | Used for |
|---|---|
| [StakeMap by CryptoVik](https://stakemap.info/) (CC BY 4.0) | Validator set, stake, stake sources, fees, client, age; archived per-epoch snapshots for changes and growth |
| [Trillium](https://trillium.so/) (CC BY 4.0) | Data center, slot time, APY, skip rate, validator revenue per epoch |
| [Stakewiz](https://stakewiz.com/) | Vote success, uptime |
| [JPool](https://jpool.one/) | Trailing APY |
| [Marinade validators API](https://marinade.finance/) | Stake change, delegators, incidents, commission rugs, VAT eligibility |
| [Solana Foundation API](https://solana.org/delegation-program) | SFDP status and stats, required client versions |
| [Ghost / sandwiched.me](https://sandwiched.me/downloads) | Sandwich rate (latest published CSV) |
| On-chain governance program | SGP votes |

```
pip install pillow cairosvg     # cairosvg is optional on macOS
python3 build.py                # writes site/
python3 -m http.server -d site  # open http://localhost:8000
```

Governance votes need an RPC endpoint: set `SOLANA_RPC_URL` or `HELIUS_API_KEY` in the environment or in a local `.env`. Without one the build still works and the vote columns stay empty.

## Classification

Operator type and summaries are maintained by hand in [`labels.json`](labels.json). Each entry matches validators by name (`re`), website (`web`) or pubkey (`key`); the first match wins. Named validators with no entry default to Independent, unless their own validator-info says core contributor, open source, DAO or Superteam. Validators with no registered name are Private.

Operator groups use only what operators declare themselves: a name that states the operator ("X by Y"), or the same leading name together with the same website domain. Nothing is inferred from keys, funding or hosting.

Corrections are welcome: open an issue or a pull request against `labels.json`.

## Caveats

- Sources are captured at different times. Stake is from the current epoch, performance is one epoch behind, and sandwich rates end at the last epoch of the latest published CSV. The page states each.
- Summaries are written from public information and have not been confirmed with each operator.
- The economics view is an estimate from on-chain revenue and one assumed infrastructure cost. It ignores off-chain income and client-specific payments.
- Contact details are only what operators publish on-chain, which is little.
