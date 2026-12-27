# Reproduce the OSS gate trust check

Run from the repository root on Linux with Git, Bash, Python and PyYAML.
The temporary repository contains only synthetic data. The first command
under test accepts a bad file because the proposed scanner always succeeds.
The workflow must instead report the sample file and exit 1.

```bash
set -euo pipefail
scratch=$(mktemp -d)
export RUNNER_TEMP="$scratch" GITHUB_EVENT_NAME=pull_request
python -c 'import yaml; print(yaml.safe_load(open(".github/workflows/oss-safety.yml"))["jobs"]["safety"]["steps"][-1]["run"])' > "$scratch/gate"
mkdir -p "$scratch/repo/scripts"
cp LICENSE NOTICE "$scratch/repo/"
cp scripts/check_hygiene.py "$scratch/repo/scripts/"
(
  cd "$scratch/repo"
  git init -q
  export GIT_AUTHOR_NAME=Fixture GIT_COMMITTER_NAME=Fixture
  export GIT_AUTHOR_EMAIL=noreply@github.com GIT_COMMITTER_EMAIL=noreply@github.com
  git add .
  git commit -qm base
  BASE=$(git rev-parse HEAD)
  export BASE
  echo 'raise SystemExit(0)' > scripts/check_hygiene.py
  printf '%s.%s.%s.%s\n' 192 168 1 2 > sample
  git add .
  git commit -qm proposal
  python scripts/check_hygiene.py --base "$BASE"
  status=0
  bash "$scratch/gate" > "$scratch/result" 2>&1 || status=$?
  test "$status" = 1
  grep -F 'sample:1: [private_or_cgnat_ip]' "$scratch/result"
)
```

The workflow extracts the scanner from the base commit outside the checkout.
For a base that predates the root option, it calls that scanner's repository
function and checks licences and commit identities separately. A missing
scanner is the only case that selects the proposed scanner on a pull request.
