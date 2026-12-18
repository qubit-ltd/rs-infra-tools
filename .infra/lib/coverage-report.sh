#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
project_root=${RS_INFRA_PROJECT_ROOT:-$(cd "$script_dir/../.." && pwd -P)}
shared_root=${RS_INFRA_SHARED_ROOT:-$(cd "$script_dir/../.." && pwd -P)}
source "$shared_root/.infra/lib/cleanup-build-artifacts.sh"
cd "$project_root"

coverage_config="$project_root/.infra/coverage/coverage.json"
coverage_scope="default-members"
if [[ -f "$coverage_config" ]]; then
    coverage_scope=$(jq -r '.scope // "default-members"' "$coverage_config")
fi
report_args=()
metadata=$(cargo metadata --no-deps --format-version 1 --manifest-path "$project_root/Cargo.toml")
excluded_packages=$(jq -c '.exclude_packages // []' "$coverage_config" 2>/dev/null || printf '[]')
case "$coverage_scope" in
    workspace)
        mapfile -t package_names < <(jq -r \
            --argjson excluded "$excluded_packages" \
            '. as $metadata
             | $metadata.packages[]
             | select(.id as $id | $metadata.workspace_members | index($id))
             | select(.name as $name | $excluded | index($name) | not)
             | .name' <<<"$metadata")
        ;;
    package)
        mapfile -t package_names < <(jq -r \
            --arg manifest "$project_root/Cargo.toml" \
            '.packages[] | select(.manifest_path == $manifest) | .name' <<<"$metadata")
        ;;
    default-members)
        mapfile -t package_names < <(jq -r \
            --argjson excluded "$excluded_packages" \
            '. as $metadata
             | $metadata.packages[]
             | select(.id as $id | $metadata.workspace_default_members | index($id))
             | select(.name as $name | $excluded | index($name) | not)
             | .name' <<<"$metadata")
        ;;
    *) echo "error: unsupported coverage scope '$coverage_scope'" >&2; exit 1 ;;
esac
for package_name in "${package_names[@]}"; do
    report_args+=(--package "$package_name")
done
[[ "${#package_names[@]}" -gt 0 ]] || { echo "error: coverage scope selected no packages" >&2; exit 1; }
project_toolchain=$(cd "$project_root" && env -u RUSTUP_TOOLCHAIN rustup show active-toolchain)
project_toolchain=${project_toolchain%% *}

report_root=${RS_INFRA_COVERAGE_REPORT_DIR:-$project_root}
# Keep staged files beside the final paths so every rename is on one filesystem.
mkdir -p "$report_root/target/llvm-cov"
python3 -c 'import os, sys; raise SystemExit(os.stat(sys.argv[1]).st_dev != os.stat(sys.argv[2]).st_dev)' \
    "$report_root" "$report_root/target/llvm-cov" || {
    echo "error: coverage report paths span filesystems; project: $report_root; llvm-cov: $report_root/target/llvm-cov" >&2
    exit 1
}
stage_dir=$(mktemp -d "$report_root/.coverage-report.XXXXXX")
backup_dir="$stage_dir/backup"
mkdir "$backup_dir"
published=false
declare -a destinations=(
    "$report_root/coverage.json"
    "$report_root/lcov.info"
    "$report_root/coverage.txt"
    "$report_root/target/llvm-cov/html"
    "$report_root/target/llvm-cov/cobertura.xml"
    "$report_root/ci-summary.json"
    "$report_root/coverage-badge.json"
    "$report_root/coverage-summary.md"
)
declare -a old_exists=() backup_paths=() replaced=()

rollback_publication() {
    local index path failed=false
    for ((index=${#replaced[@]} - 1; index >= 0; index--)); do
        local destination_index=${replaced[index]}
        path=${destinations[destination_index]}
        if [[ -e "$path" || -L "$path" ]]; then
            rm -rf -- "$path" || failed=true
        fi
        if [[ "${old_exists[destination_index]}" == true ]]; then
            mv -- "${backup_paths[destination_index]}" "$path" || failed=true
        fi
    done
    if [[ "$failed" == true ]]; then
        echo "error: coverage report rollback was incomplete; recovery files are in $backup_dir" >&2
        return 1
    fi
}

coverage_report_finish() {
    local status=$?
    trap - EXIT
    if [[ "$published" != true ]]; then
        rollback_publication || status=1
    fi
    if [[ "$published" == true || $status -eq 0 ]]; then
        rm -rf -- "$stage_dir"
    else
        # Preserve any backups if rollback itself failed.
        if [[ ! -d "$backup_dir" || -z "$(find "$backup_dir" -mindepth 1 -print -quit)" ]]; then
            rm -rf -- "$stage_dir"
        else
            echo "error: preserved coverage transaction recovery data at $stage_dir" >&2
        fi
    fi
    exit "$status"
}
trap coverage_report_finish EXIT

mkdir -p "$stage_dir/llvm-cov"
env -u LLVM_COV -u LLVM_PROFDATA "RUSTUP_TOOLCHAIN=$project_toolchain" \
    cargo llvm-cov report "${report_args[@]}" --json --output-path "$stage_dir/coverage.json"
env -u LLVM_COV -u LLVM_PROFDATA "RUSTUP_TOOLCHAIN=$project_toolchain" \
    cargo llvm-cov report "${report_args[@]}" --lcov --output-path "$stage_dir/lcov.info"
env -u LLVM_COV -u LLVM_PROFDATA "RUSTUP_TOOLCHAIN=$project_toolchain" \
    cargo llvm-cov report "${report_args[@]}" --cobertura --output-path "$stage_dir/llvm-cov/cobertura.xml"
env -u LLVM_COV -u LLVM_PROFDATA "RUSTUP_TOOLCHAIN=$project_toolchain" \
    cargo llvm-cov report "${report_args[@]}" --text --output-path "$stage_dir/coverage.txt"
env -u LLVM_COV -u LLVM_PROFDATA "RUSTUP_TOOLCHAIN=$project_toolchain" \
    cargo llvm-cov report "${report_args[@]}" --html --output-dir "$stage_dir/llvm-cov"

jq -e '.data | type == "array" and length > 0' "$stage_dir/coverage.json" >/dev/null
[[ -s "$stage_dir/lcov.info" && -s "$stage_dir/coverage.txt" && \
    -s "$stage_dir/llvm-cov/cobertura.xml" && -s "$stage_dir/llvm-cov/html/index.html" ]] || {
    echo "error: coverage report generation produced an incomplete artifact set" >&2
    exit 1
}
python3 - "$stage_dir/llvm-cov/cobertura.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

ET.parse(sys.argv[1])
PY
jq '
  reduce .data[] as $item (
    {functions:{covered:0,count:0},lines:{covered:0,count:0},regions:{covered:0,count:0}};
    .functions.covered += ($item.totals.functions.covered // 0)
    | .functions.count += ($item.totals.functions.count // 0)
    | .lines.covered += ($item.totals.lines.covered // 0)
    | .lines.count += ($item.totals.lines.count // 0)
    | .regions.covered += ($item.totals.regions.covered // 0)
    | .regions.count += ($item.totals.regions.count // 0)
  )
' "$stage_dir/coverage.json" > "$stage_dir/ci-summary.json"
line_percent=$(jq -r 'if .lines.count == 0 then 0 else ((.lines.covered * 10000 / .lines.count | round) / 100) end' "$stage_dir/ci-summary.json")
line_whole=${line_percent%.*}
if [[ "$line_whole" -ge 90 ]]; then color=4c1
elif [[ "$line_whole" -ge 80 ]]; then color=97ca00
elif [[ "$line_whole" -ge 70 ]]; then color=dfb317
elif [[ "$line_whole" -ge 60 ]]; then color=fe7d37
else color=e05d44
fi
jq -n --arg message "${line_percent}%" --arg color "$color" \
    '{schemaVersion:1,label:"coverage",message:$message,color:$color}' > "$stage_dir/coverage-badge.json"
{
    echo '## Code coverage'
    echo
    echo '| Metric | Covered | Total | Coverage |'
    echo '| --- | ---: | ---: | ---: |'
    jq -r '
      def pct($m): if $m.count == 0 then "n/a" else "\(((($m.covered * 10000 / $m.count) | round) / 100))%" end;
      ["functions", "lines", "regions"][] as $key
      | .[$key] as $m
      | "| \($key) | \($m.covered) | \($m.count) | \(pct($m)) |"
    ' "$stage_dir/ci-summary.json"
    echo
    echo '- HTML report: artifact `coverage-reports`, path `target/llvm-cov/html/index.html`.'
    echo '- LCOV report: artifact `coverage-reports`, path `lcov.info`.'
    echo '- Shields endpoint: artifact `coverage-reports`, path `coverage-badge.json`.'
    echo
    echo '- Full text report: artifact `coverage-reports`, path `coverage.txt`.'
} > "$stage_dir/coverage-summary.md"
[[ -s "$stage_dir/ci-summary.json" && -s "$stage_dir/coverage-badge.json" && \
    -s "$stage_dir/coverage-summary.md" ]] || {
    echo "error: coverage summary generation produced an incomplete artifact set" >&2
    exit 1
}

mkdir -p "$stage_dir/llvm-cov/html"
for index in "${!destinations[@]}"; do
    path=${destinations[index]}
    if [[ -e "$path" || -L "$path" ]]; then
        old_exists[index]=true
        backup_paths[index]="$backup_dir/$index"
    else
        old_exists[index]=false
        backup_paths[index]=
    fi
done
for index in "${!destinations[@]}"; do
    path=${destinations[index]}
    if [[ "${old_exists[index]}" == true ]]; then
        mv -- "$path" "${backup_paths[index]}"
    fi
    replaced+=("$index")
    case "$index" in
        0|1|2|5|6|7) source_path="$stage_dir/${path##*/}" ;;
        3) source_path="$stage_dir/llvm-cov/html" ;;
        4) source_path="$stage_dir/llvm-cov/cobertura.xml" ;;
    esac
    mv -- "$source_path" "$path"
done
published=true
rm -rf -- "$backup_dir"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    cat "$report_root/coverage-summary.md" >> "$GITHUB_STEP_SUMMARY"
fi
