#!/usr/bin/env bash
# Publish a release on GitHub together with get.sh, the file people install rureach with. Run from the commit of the
# release, which is already on main with its version in pyproject.toml:
#   deploy/release.sh v0.6.0 notes.md             publish; notes.md is the text of the release
#   deploy/release.sh --dry-run v0.6.0 notes.md   the same checks, then show the command and stop
#   deploy/release.sh --build v0.6.0 FILE         only write get.sh of that release to FILE
# gh uploads the file while the release is still a draft, so releases/latest/download/get.sh never answers 404.
# The tag appears with the release; then .github/workflows/release.yml checks everything again and publishes to PyPI.
set -euo pipefail

repo=umbrella-at/rureach
root="$(cd "$(dirname "$0")/.." && pwd)"
empty='    local release=""'

fail() {
    echo "release: $1" >&2
    exit 1
}

# get.sh with the tag written in. Anything unexpected in the file stops here: a release without get.sh, or with one that
# installs another version, breaks the installation for everybody.
build() {
    local tag=$1 out=$2
    [ -s "$root/deploy/get.sh" ] || fail "no deploy/get.sh"
    [ "$(grep -cxF -- "$empty" "$root/deploy/get.sh")" = 1 ] || fail "deploy/get.sh must have exactly one line:$empty"
    sed "s/^$empty\$/    local release=\"$tag\"/" "$root/deploy/get.sh" >"$out"
    [ "$(grep -cxF -- "    local release=\"$tag\"" "$out")" = 1 ] || fail "the tag was not written into get.sh"
    bash -n "$out" || fail "get.sh is broken"
}

mode=publish
case "${1:-}" in --dry-run | --build)
    mode=${1#--}
    shift
    ;;
esac
[ $# = 2 ] || fail "usage: deploy/release.sh [--dry-run] TAG NOTES, deploy/release.sh --build TAG FILE"
tag=$1
[[ $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "a tag looks like v0.6.0, not like $tag"
if [ "$mode" = build ]; then
    build "$tag" "$2"
    exit 0
fi

notes=$2
[ -s "$notes" ] || fail "no text of the release in $notes"
git() { command git -C "$root" "$@"; }
grep -qxF "version = \"${tag#v}\"" "$root/pyproject.toml" || fail "the version in pyproject.toml is not ${tag#v}"
[ -z "$(git status --porcelain)" ] || fail "there are uncommitted changes"
head=$(git rev-parse HEAD)
[ "$(git ls-remote origin refs/heads/main | cut -f1)" = "$head" ] || fail "this commit is not the head of main on GitHub"
[ -z "$(git ls-remote --tags origin "refs/tags/$tag")" ] || fail "the tag $tag is already on GitHub"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
build "$tag" "$work/get.sh"
create=(gh release create "$tag" "$work/get.sh" --repo "$repo" --target "$head" --title "${tag#v}" --notes-file "$notes" --latest)
if [ "$mode" = dry-run ]; then
    echo "nothing is published, the command would be:"
    printf ' %q' "${create[@]}"
    echo
    exit 0
fi
"${create[@]}"

# what people get now
for try in 1 2 3 4 5; do
    if curl -fsSL "https://github.com/$repo/releases/latest/download/get.sh" | cmp -s - "$work/get.sh"; then
        echo "get.sh of $tag is in place, sha256 $(shasum -a 256 "$work/get.sh" | cut -d' ' -f1)"
        exit 0
    fi
    [ "$try" = 5 ] || sleep 3
done
fail "the release is published, but releases/latest/download/get.sh is not the file that was attached: look at it now"
