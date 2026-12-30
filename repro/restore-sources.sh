#!/usr/bin/env bash
set -euo pipefail

replay_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source_dir="${1:-$replay_dir/../src}"
mkdir -p "$source_dir"
source_dir="$(cd "$source_dir" && pwd)"

restore_source() {
  local name="$1" remote="$2" base="$3" expected="$4"
  local checkout="$source_dir/$name" metadata parent expected_tree revision
  mkdir "$checkout"
  git -C "$checkout" init -q
  git -C "$checkout" remote add origin "$remote"
  git -C "$checkout" fetch -q --depth=1 origin "$base"
  git -C "$checkout" checkout -q --detach FETCH_HEAD

  for metadata in "$replay_dir/$name"/*.commit; do
    expected_tree="$(sed -n '1s/^tree //p' "$metadata")"
    parent="$(sed -n '2s/^parent //p' "$metadata")"
    test "$(git -C "$checkout" rev-parse HEAD)" = "$parent"
    git -C "$checkout" apply --index "${metadata%.commit}.patch"
    test "$(git -C "$checkout" write-tree)" = "$expected_tree"
    revision="$(git -C "$checkout" hash-object -t commit -w "$metadata")"
    git -C "$checkout" read-tree "$revision"
    git -C "$checkout" checkout -q --detach "$revision"
  done
  test "$(git -C "$checkout" rev-parse HEAD)" = "$expected"
  test -z "$(git -C "$checkout" status --porcelain)"
}

restore_source ai https://github.com/praxis-proxy/ai.git \
  4b076ff4a2e990b293e3473fc550d9861ecbb255 fd84164acebf01a133d11a42e1e69cfecbd5747b
restore_source core https://github.com/praxis-proxy/praxis.git \
  ed9053268a678074bb5eb35689a2059516da347c 344eef55c7f9b236d2fb003ad3c4cbf9f1436194

git -C "$source_dir/ai" apply "$replay_dir/praxis-ai.patch"
git -C "$source_dir/ai" config core.abbrev 8
printf 'Restored AI and Core under %s\n' "$source_dir"
