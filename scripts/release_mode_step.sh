set -euo pipefail
# intentumdiff-release-contract: 1
# Repo release: a v* tag pushed here. Orchestrated release: buchochelliq-labs/intentumdiff-release
# made an annotated tag ending "Release-Orchestrator: <its run URL>" and dispatched this
# workflow on it; the orchestrator owns that decision and every pin. This step only reads
# the marker, so one tag never publishes twice.
run_url='^https://github\.com/buchochelliq-labs/intentumdiff-release/actions/runs/[0-9]+(/attempts/[0-9]+)?$'
marker() {
  local target
  target=$(gh api "repos/$REPOSITORY/git/ref/tags/$REF_NAME" --jq '.object.type + " " + .object.sha') || return 1
  [ "${target%% *}" = tag ] || return 0
  gh api "repos/$REPOSITORY/git/tags/${target#* }" --jq .message \
    | sed -n 's/^Release-Orchestrator:[[:space:]]*//p' | sed 's/[[:space:]]*$//'
}
fail() { echo "::error::$1" >&2; exit 1; }
on_tag=false
case "$REF" in refs/tags/v[0-9]*) on_tag=true ;; esac
tag_marker=""
if $on_tag; then
  tag_marker=$(marker) || fail "cannot read tag $REF_NAME"
  if [ -n "$tag_marker" ] && ! [[ "$tag_marker" =~ $run_url ]]; then
    fail "tag $REF_NAME names a release orchestrator other than intentumdiff-release: $tag_marker"
  fi
fi
case "$EVENT_NAME" in
  push)
    if ! $on_tag; then mode=none
    elif [ -n "$tag_marker" ]; then mode=deferred
    else mode=repo; fi ;;
  workflow_dispatch)
    if [ -n "${ORCHESTRATOR_RUN:-}" ]; then
      [[ "$ORCHESTRATOR_RUN" =~ $run_url ]] || fail "orchestrator_run is not a run of intentumdiff-release"
      if [ "${DRY_RUN:-}" = true ]; then mode=orchestrated-dry-run
      elif ! $on_tag; then fail "an orchestrated release runs on its tag, not $REF"
      elif [ -z "$tag_marker" ]; then fail "$REF_NAME was not made by intentumdiff-release; a repo release publishes from its own tag push"
      else mode=orchestrated; fi
    elif [ "${DISPATCH_PUBLISHES_FROM_TAG:-false}" = true ] && $on_tag && [ "${DRY_RUN:-}" != true ]; then mode=repo
    else mode=rehearsal; fi ;;
  *) mode=none ;;
esac
echo "mode=$mode" >> "$GITHUB_OUTPUT"
{ echo "### Release mode: \`$mode\`"; [ -n "$tag_marker" ] && echo "Tag made by $tag_marker"; [ -n "${ORCHESTRATOR_RUN:-}" ] && echo "Dispatched by $ORCHESTRATOR_RUN"; true; } >> "$GITHUB_STEP_SUMMARY"
echo "release mode: $mode"
