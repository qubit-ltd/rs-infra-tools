#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
project_root=${RS_INFRA_PROJECT_ROOT:-$(cd "$script_dir/../.." && pwd -P)}
shared_root=${RS_INFRA_SHARED_ROOT:-$(cd "$script_dir/../.." && pwd -P)}
checkout_branch=
checkout_package=
revision=
config="$project_root/.infra/ci/local-path-dependencies.tsv"
mode=${1:-prepare}

# Register cleanup before the prepare fast path can run Python and exit. Locked checks
# are the only mode that must remain read-only.
if [[ "$mode:$#" != --check-locked:1 ]]; then
    source "$shared_root/.infra/lib/cleanup-build-artifacts.sh"
fi

case "$mode:$#" in
    prepare:0)
        if [[ -f "$project_root/Cargo.toml" ]]; then
            export RS_INFRA_PROJECT_ROOT="$project_root"
            export RS_INFRA_SHARED_ROOT="$shared_root"
            python_cmd=${RS_INFRA_PYTHON:-python3}
            if ! "$python_cmd" -c 'import tomllib' 2>/dev/null; then
                echo "error: Python 3.11 or later is required to prepare Cargo path dependencies" >&2
                exit 2
            fi
            bash_executable=$(command -v "$BASH")
            case "$(uname -s)" in
                MINGW* | MSYS* | CYGWIN*)
                    bash_executable=$(cygpath -aw "$bash_executable")
                    [[ "$bash_executable" == *.exe ]] || bash_executable="${bash_executable}.exe"
                    ;;
            esac
            "$python_cmd" "$script_dir/prepare-cargo-path-dependencies.py" "$project_root" "${BASH_SOURCE[0]}" "$bash_executable"
            exit
        fi
        ;;
    --check-locked:1 | --checkout-default:3 | --checkout-default:4 | --checkout-default:5 | \
        --checkout-branch:4 | --checkout-branch:5) ;;
    *) echo "usage: $0 [--check-locked]" >&2; exit 2 ;;
esac

if [[ "$mode" == --check-locked && -f "$project_root/Cargo.toml" ]]; then
    python_cmd=${RS_INFRA_PYTHON:-python3}
    if ! "$python_cmd" -c 'import tomllib' 2>/dev/null; then
        echo "error: Python 3.11 or later is required to check Cargo path dependencies" >&2
        exit 2
    fi
    bash_executable=$(command -v "$BASH")
    set +e
    "$python_cmd" "$script_dir/prepare-cargo-path-dependencies.py" "$project_root" "${BASH_SOURCE[0]}" "$bash_executable" --check-locked
    metadata_status=$?
    set -e
    if (( metadata_status != 3 )); then
        exit "$metadata_status"
    fi
    if [[ -n "${RS_INFRA_PATH_DEPENDENCY_SNAPSHOT:-}" ]]; then
        exit 0
    fi
fi

source "$shared_root/.infra/lib/network-retry.sh"

if [[ "$mode" != --checkout-default && "$mode" != --checkout-branch && ! -f "$config" ]]; then
    [[ "$mode" != --check-locked ]] && exit 0
    echo "error: locked dependency list is missing: $config" >&2
    exit 1
fi

if [[ "$mode" == --checkout-default || "$mode" == --checkout-branch ]]; then
    if [[ "$mode" == --checkout-branch ]]; then
        [[ -n "$4" ]] && git check-ref-format --branch "$4" >/dev/null || {
            echo "error: invalid explicit dependency branch '$4'" >&2; exit 2;
        }
        checkout_branch=$4
        checkout_package=${5:-}
    elif [[ "$mode" == --checkout-default ]]; then
        checkout_package=${4:-}
        if (( $# == 5 )); then
            [[ "${5:-}" =~ ^[[:xdigit:]]{40}$ ]] || {
                echo "error: invalid explicit dependency SHA '${5:-}' (expected 40 hexadecimal characters)" >&2
                exit 2
            }
            revision=${5,,}
        else
            revision=default
        fi
    fi
    if [[ -n "$checkout_package" ]]; then
        case "/$checkout_package/" in
            *"/../"* )
                echo "error: invalid dependency package path '$checkout_package'" >&2; exit 2 ;;
        esac
        [[ "$checkout_package" != /* ]] || {
            echo "error: invalid dependency package path '$checkout_package'" >&2; exit 2;
        }
    fi
    exec 3< <(printf '%s\t%s\t%s\n' "$2" "$3" "$revision")
else
    exec 3< "$config"
fi

# Pick an exact-destination, no-clobber rename implementation. BSD mv has no
# equivalent of GNU -T, so do not use its directory-merge behavior as fallback.
publish_mv=
for candidate in mv gmv; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" --help 2>&1 | grep -q -- ' -T'; then
        publish_mv=$candidate
        break
    fi
done
publish_python=
if [[ -z "$publish_mv" && "$(uname -s)" == Darwin ]]; then
    candidate_python=${RS_INFRA_PYTHON:-python3}
    if command -v "$candidate_python" >/dev/null 2>&1; then
        publish_python=$candidate_python
    fi
fi

is_checkout_root() {
    local candidate_root git_root
    [[ -d "$1" && ( -d "$1/.git" || -f "$1/.git" ) ]] || return 1
    candidate_root=$(cd "$1" 2>/dev/null && pwd -P) || return 1
    git_root=$(git -C "$candidate_root" rev-parse --show-toplevel 2>/dev/null) || return 1
    git_root=$(cd "$git_root" 2>/dev/null && pwd -P) || return 1
    [[ "$candidate_root" == "$git_root" ]]
}

canonical_repository_url() {
    local url=$1
    case "$url" in
        git@*:* ) url="${url#git@}"; url="${url/://}" ;;
        ssh://git@* ) url="${url#ssh://git@}" ;;
        https://* ) url="${url#https://}" ;;
        http://* ) url="${url#http://}" ;;
    esac
    url=${url%/}
    printf '%s\n' "${url%.git}"
}

validate_existing_checkout() {
    local relative_path=$1 target=$2 expected_url=$3 expected_revision=$4
    local actual_revision actual_status actual_url expected_canonical actual_canonical
    if ! is_checkout_root "$target"; then
        echo "error: dependency '$relative_path' is not a Git checkout root (expected $expected_revision)" >&2
        return 1
    fi
    actual_url=$(git -C "$target" remote get-url origin 2>&1) || {
        echo "error: cannot read origin for '$relative_path': $actual_url" >&2
        return 1
    }
    expected_canonical=$(canonical_repository_url "$expected_url")
    actual_canonical=$(canonical_repository_url "$actual_url")
    if [[ "$actual_canonical" != "$expected_canonical" ]]; then
        echo "error: dependency '$relative_path' origin mismatch: actual $actual_url; expected $expected_url" >&2
        return 1
    fi
    actual_revision=$(git -C "$target" rev-parse HEAD 2>&1) || {
        echo "error: cannot read HEAD for '$relative_path': $actual_revision" >&2
        return 1
    }
    if [[ "$actual_revision" != "$expected_revision" ]]; then
        echo "error: dependency '$relative_path' HEAD mismatch: actual $actual_revision; expected $expected_revision" >&2
        return 1
    fi
    if actual_status=$(git -C "$target" status --porcelain --untracked-files=all 2>&1); then
        :
    else
        local status_exit=$?
        echo "error: cannot read working-tree status for '$relative_path' (exit $status_exit): $actual_status" >&2
        return 1
    fi
    if [[ -n "$actual_status" ]]; then
        echo "error: dependency '$relative_path' is dirty at $actual_revision; expected clean checkout at $expected_revision" >&2
        printf 'actual status:\n%s\n' "$actual_status" >&2
        return 1
    fi
}

while IFS=$'\t' read -r relative_path repository_url revision; do
    [[ -z "$relative_path" || "$relative_path" == \#* ]] && continue
    [[ "$mode" != --checkout-branch ]] || revision=$checkout_branch
    case "$(canonical_repository_url "$repository_url")" in
        github.com/qubit-ltd/rs-infra-tools | github.com/qubit-ltd/rs-infra-ci | \
        github.com/qubit-ltd/rs-infra-coverage | github.com/qubit-ltd/rs-infra-dependency | \
        github.com/qubit-ltd/rs-infra-pages | github.com/qubit-ltd/rs-infra-platform | \
        github.com/qubit-ltd/rs-infra-style | github.com/qubit-ltd/rs-infra-verify)
            echo "warning: ignoring legacy infrastructure tool entry '$relative_path' in $config; remove this entry to use only project path dependencies in the table" >&2
            continue
            ;;
    esac
    revision=${revision%$'\r'}
    [[ "$relative_path" == ../* && "$relative_path" != *$'\t'* ]] || {
        echo "error: invalid local dependency path '$relative_path'" >&2; exit 1;
    }
    [[ -n "$repository_url" && -n "$revision" ]] || {
        echo "error: incomplete local dependency entry '$relative_path'" >&2; exit 1;
    }
    target="$project_root/$relative_path"
    if [[ "$mode" == --check-locked ]]; then
        if [[ ! -e "$target" ]]; then
            echo "error: locked dependency '$relative_path' is missing (expected $revision)" >&2
            exit 1
        fi
        validate_existing_checkout "$relative_path" "$target" "$repository_url" "$revision"
        continue
    fi
    if is_checkout_root "$target"; then
        [[ "$mode" != --checkout-default && "$mode" != --checkout-branch ]] || continue
        [[ "${RS_INFRA_TRUST_EXISTING_PATH_DEPENDENCIES:-0}" != 1 ]] || continue
        validate_existing_checkout "$relative_path" "$target" "$repository_url" "$revision"
        continue
    elif [[ -e "$target" || -L "$target" ]]; then
        echo "error: refusing to replace existing dependency path '$relative_path'" >&2
        exit 1
    fi

    [[ -n "$publish_mv" || -n "$publish_python" ]] || {
        echo "error: preparing missing dependency '$relative_path' requires GNU mv with -T -n or gmv, or Darwin renamex_np with Python 3" >&2
        exit 1
    }

    parent=$(dirname "$target")
    name=$(basename "$target")
    mkdir -p "$parent"
    staging=$(mktemp -d "$parent/.${name}.prepare.XXXXXX")
    lock="$parent/.${name}.prepare-publish.lock"
    lock_owned=false
    cleanup() {
        [[ -n "${staging:-}" ]] && rm -rf "$staging"
        if [[ "${lock_owned:-false}" == true ]]; then
            rmdir "$lock"
        fi
    }
    trap cleanup EXIT

    checkout="$staging/checkout-${staging##*.}"
    if [[ "$mode" == --checkout-default && "$revision" == default ]]; then
        infra_run_with_retry "clone $repository_url default branch" \
            git -c http.connectTimeout="${RS_INFRA_GIT_CONNECT_TIMEOUT_SECONDS:-30}" \
            clone --depth 1 -- "$repository_url" "$checkout"
    elif [[ "$mode" == --checkout-branch ]]; then
        infra_run_with_retry "clone $repository_url branch $revision" \
            git -c http.connectTimeout="${RS_INFRA_GIT_CONNECT_TIMEOUT_SECONDS:-30}" \
            clone --depth 1 --single-branch --branch "$revision" -- "$repository_url" "$checkout"
    elif [[ "$revision" =~ ^[[:xdigit:]]{40}$ ]]; then
        git init "$checkout"
        git -C "$checkout" remote add origin "$repository_url"
        infra_run_with_retry "fetch $repository_url revision $revision" \
            git -c http.connectTimeout="${RS_INFRA_GIT_CONNECT_TIMEOUT_SECONDS:-30}" \
            -C "$checkout" fetch --depth 1 origin "$revision"
        git -C "$checkout" checkout --detach FETCH_HEAD
    else
        infra_run_with_retry "clone $repository_url branch $revision" \
            git -c http.connectTimeout="${RS_INFRA_GIT_CONNECT_TIMEOUT_SECONDS:-30}" \
            clone --depth 1 --branch "$revision" "$repository_url" "$checkout"
    fi

    actual_revision=$(git -C "$checkout" rev-parse HEAD 2>&1) || {
        echo "error: cannot verify staged dependency '$relative_path': $actual_revision" >&2
        exit 1
    }
    if [[ "$mode" == --checkout-branch ]]; then
        actual_branch=$(git -C "$checkout" branch --show-current 2>&1) || {
            echo "error: cannot verify staged dependency '$relative_path' branch: $actual_branch" >&2
            exit 1
        }
        if [[ "$actual_branch" != "$revision" ]]; then
            echo "error: staged dependency '$relative_path' branch mismatch: actual $actual_branch; expected $revision" >&2
            exit 1
        fi
    fi
    if [[ "$revision" =~ ^[[:xdigit:]]{40}$ && "$actual_revision" != "$revision" ]]; then
        echo "error: staged dependency '$relative_path' HEAD mismatch: actual $actual_revision; expected $revision" >&2
        exit 1
    fi
    if actual_status=$(git -C "$checkout" status --porcelain --untracked-files=all 2>&1); then
        :
    else
        status_exit=$?
        echo "error: cannot verify staged dependency '$relative_path' status (exit $status_exit): $actual_status" >&2
        exit 1
    fi
    if [[ -n "$actual_status" ]]; then
        echo "error: staged dependency '$relative_path' is dirty: $actual_status" >&2
        exit 1
    fi

    if [[ -n "$checkout_package" ]]; then
        package_manifest="$checkout/$checkout_package/Cargo.toml"
        if [[ ! -f "$package_manifest" || ! -d "$checkout/$checkout_package" ]]; then
            echo "error: staged dependency '$relative_path' does not contain package '$checkout_package'" >&2
            exit 1
        fi
        checkout_root=$(cd "$checkout" && pwd -P)
        package_root=$(cd "$checkout/$checkout_package" && pwd -P) || {
            echo "error: cannot resolve staged dependency package '$checkout_package'" >&2
            exit 1
        }
        case "$package_root" in
            "$checkout_root" | "$checkout_root"/*) ;;
            *) echo "error: staged dependency package '$checkout_package' resolves outside checkout" >&2; exit 1 ;;
        esac
    fi

    if ! mkdir "$lock"; then
        echo "error: another dependency preparation is publishing '$relative_path'" >&2
        exit 1
    fi
    lock_owned=true
    if [[ -e "$target" || -L "$target" ]]; then
        echo "error: refusing to replace existing dependency path '$relative_path'" >&2
        exit 1
    fi
    move_status=0
    if [[ -n "$publish_mv" ]]; then
        if "$publish_mv" -Tn "$checkout" "$target"; then
            :
        else
            move_status=$?
        fi
    else
        if "$publish_python" -c 'import ctypes, errno, os, sys
source, destination = sys.argv[1:]
renamex_np = ctypes.CDLL(None, use_errno=True).renamex_np
renamex_np.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
renamex_np.restype = ctypes.c_int
result = renamex_np(os.fsencode(source), os.fsencode(destination), 0x00000004)
if result != 0:
    error = ctypes.get_errno()
    raise OSError(error, os.strerror(error), destination)' "$checkout" "$target"; then
            :
        else
            move_status=$?
        fi
    fi
    if [[ -e "$checkout" || -L "$checkout" ]]; then
        if [[ -e "$target" || -L "$target" ]]; then
            echo "error: dependency path '$relative_path' appeared during publication; preserving it" >&2
        elif (( move_status != 0 )); then
            publisher=mv
            [[ -n "$publish_mv" ]] || publisher=Darwin\ renamex_np
            echo "error: failed to publish dependency path '$relative_path' ($publisher exit $move_status)" >&2
        else
            echo "error: failed to publish dependency path '$relative_path'" >&2
        fi
        exit 1
    fi
    if (( move_status != 0 )); then
        publisher=mv
        [[ -n "$publish_mv" ]] || publisher=Darwin\ renamex_np
        echo "error: failed to publish dependency path '$relative_path' ($publisher exit $move_status)" >&2
        exit 1
    fi

    rm -rf "$staging"
    staging=
    rmdir "$lock"
    lock_owned=false
    trap - EXIT
done <&3
