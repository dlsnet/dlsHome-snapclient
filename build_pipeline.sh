#!/bin/zsh

set -euo pipefail

readonly SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
readonly PROJECT_DIR="${SCRIPT_DIR}"
readonly BASE_SDKCONFIG="${PROJECT_DIR}/sdkconfig.defaults"
readonly DEFAULT_IDF_PATH="${HOME}/esp/esp-idf-v6.1.1"

usage() {
  cat <<'EOF'
Usage: ./build_pipeline.sh [wifi|ethernet] [idf.py args...]
       RELEASE_SEQUENCE=0000000001 RELEASE_SIGNING_KEY=/private/key.pem ./build_pipeline.sh release [wifi|ethernet]

If no pipeline is provided, the script will ask.
If no idf.py args are provided, the default target is: build
EOF
}

choose_pipeline() {
  local answer
  local lowered_answer

  printf 'Choose build pipeline:\n' >&2
  printf '  1) wifi\n' >&2
  printf '  2) ethernet\n' >&2
  printf 'Selection [1/2]: ' >&2
  read -r answer
  lowered_answer="$(printf '%s' "$answer" | tr '[:upper:]' '[:lower:]')"

  case "$lowered_answer" in
    1|wifi|w)
      printf 'wifi\n'
      ;;
    2|ethernet|eth|e)
      printf 'ethernet\n'
      ;;
    *)
      printf 'Invalid selection: %s\n' "$answer" >&2
      return 1
      ;;
  esac
}

merge_sdkconfig() {
  local base_file="$1"
  local overlay_file="$2"
  local output_file="$3"

  mkdir -p "$(dirname "$output_file")"
  awk '
    function config_key(line, key) {
      if (line ~ /^CONFIG_[A-Za-z0-9_]+=/) {
        split(line, parts, "=")
        return parts[1]
      }
      if (line ~ /^# CONFIG_[A-Za-z0-9_]+ is not set$/) {
        key = line
        sub(/^# /, "", key)
        sub(/ is not set$/, "", key)
        return key
      }
      return ""
    }
    FNR == NR {
      overlay[++overlay_count] = $0
      key = config_key($0)
      if (key != "") {
        overrides[key] = 1
      }
      next
    }
    {
      key = config_key($0)
      if (key == "" || !(key in overrides)) {
        print
      }
    }
    END {
      for (i = 1; i <= overlay_count; ++i) {
        print overlay[i]
      }
    }
  ' "$overlay_file" "$base_file" > "$output_file"
}

config_enabled() {
  local config_file="$1"
  local key="$2"

  grep -q "^${key}=y$" "$config_file"
}

config_value() {
  local config_file="$1"
  local key="$2"
  local line

  line="$(grep -E "^${key}=" "$config_file" | tail -n 1 || true)"
  line="${line#*=}"
  line="${line#\"}"
  line="${line%\"}"
  printf '%s\n' "$line"
}

assert_no_wifi_credentials() {
  if grep -Eq '^CONFIG_WIFI_(SSID|PASSWORD)=' "$@"; then
    printf 'Wi-Fi credentials must be configured over USB after flashing.\n' >&2
    return 1
  fi
}

assert_release_config() {
  local config_file="$1"
  local option

  assert_no_wifi_credentials "$config_file" || return 1
  if [[ "$(config_value "$config_file" CONFIG_IDF_TARGET)" != "esp32s3" ]] || \
     [[ "$(config_value "$config_file" CONFIG_ESPTOOLPY_FLASHSIZE_16MB)" != "y" ]] || \
     { [[ -n "$(config_value "$config_file" CONFIG_ESPTOOLPY_FLASHSIZE)" ]] && \
       [[ "$(config_value "$config_file" CONFIG_ESPTOOLPY_FLASHSIZE)" != "16MB" ]]; } || \
     grep -E '^CONFIG_ESPTOOLPY_FLASHSIZE_[^=]+=y$' "$config_file" | grep -v '^CONFIG_ESPTOOLPY_FLASHSIZE_16MB=y$' | grep -q .; then
    printf 'Release requires the supported ESP32-S3 board with 16 MB flash.\n' >&2
    return 1
  fi
  if config_enabled "$config_file" CONFIG_DAC_TAS5805M || \
     ! config_enabled "$config_file" CONFIG_DAC_PCM5102A; then
    printf 'Release requires the supported PCM5102A DAC board.\n' >&2
    return 1
  fi
  if ! config_enabled "$config_file" CONFIG_ENABLE_WIFI_PROVISIONING; then
    printf 'Release requires Wi-Fi provisioning.\n' >&2
    return 1
  fi
  if ! config_enabled "$config_file" CONFIG_ESP_CONSOLE_NONE || \
     ! config_enabled "$config_file" CONFIG_ESP_CONSOLE_SECONDARY_NONE || \
     config_enabled "$config_file" CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG || \
     config_enabled "$config_file" CONFIG_ESP_CONSOLE_SECONDARY_USB_SERIAL_JTAG; then
    printf 'Release requires console-free provisioning transport.\n' >&2
    return 1
  fi
  if ! config_enabled "$config_file" CONFIG_RELEASE_TELEMETRY; then
    printf 'Release requires serial telemetry for live qualification.\n' >&2
    return 1
  fi
  if ! config_enabled "$config_file" CONFIG_IMPROV_USB_SERIAL_JTAG || \
     config_enabled "$config_file" CONFIG_IMPROV_UART0_ADAPTER; then
    printf 'Release telemetry requires USB Serial/JTAG Improv.\n' >&2
    return 1
  fi
  for option in SECURE_SIGNED_APPS_NO_SECURE_BOOT SECURE_SIGNED_ON_UPDATE_NO_SECURE_BOOT \
                SECURE_SIGNED_APPS_RSA_SCHEME SECURE_BOOT_BUILD_SIGNED_BINARIES \
                BOOTLOADER_APP_ROLLBACK_ENABLE; do
    if ! config_enabled "$config_file" "CONFIG_${option}"; then
      printf 'Release requires signed images and rollback support.\n' >&2
      return 1
    fi
  done
  if config_enabled "$config_file" CONFIG_SECURE_BOOT || \
     config_enabled "$config_file" CONFIG_SECURE_FLASH_ENC_ENABLED; then
    printf 'Release does not enable hardware secure boot or flash encryption.\n' >&2
    return 1
  fi
  for option in ALWAYS ON_POWER_ON IN_DEEP_SLEEP; do
    if ! grep -q "^# CONFIG_BOOTLOADER_SKIP_VALIDATE_${option} is not set$" "$config_file" || \
       config_enabled "$config_file" "CONFIG_BOOTLOADER_SKIP_VALIDATE_${option}"; then
      printf 'Release requires boot image validation on every boot path.\n' >&2
      return 1
    fi
  done
}

ensure_idf_env() {
  local python_env
  local had_nounset=0

  export IDF_PATH="${IDF_PATH:-$DEFAULT_IDF_PATH}"
  if [[ -z "${IDF_PYTHON_ENV_PATH:-}" ]]; then
    for python_env in "${HOME}"/.espressif/python_env/idf6.1_py*_env(N); do
      if [[ -x "${python_env}/bin/python" ]]; then
        export IDF_PYTHON_ENV_PATH="${python_env}"
        break
      fi
    done
  fi

  if [[ ! -f "${IDF_PATH}/export.sh" ]]; then
    printf 'ESP-IDF export script not found: %s\n' "${IDF_PATH}/export.sh" >&2
    exit 1
  fi

  case "$-" in
    *u*)
      had_nounset=1
      set +u
      ;;
  esac

  # shellcheck disable=SC1090
  . "${IDF_PATH}/export.sh" >/dev/null

  if [[ "$had_nounset" -eq 1 ]]; then
    set -u
  fi
}

release_checkout_clean() {
  local checkout="$1"
  local revision="$2"
  [[ "$(git -C "$checkout" rev-parse --verify HEAD)" == "$revision" ]] &&
    [[ -z "$(git -C "$checkout" status --porcelain --ignore-submodules=none)" ]]
}

release_build_unlock() {
  if [[ -n "$release_lock" ]]; then
    rmdir "$release_lock"
    release_lock=""
  fi
}

prepare_release_source() {
  local origin="$1"
  local destination="$2"
  local revision="$3"
  local entry submodule submodule_revision

  git clone --quiet --no-local --no-checkout "$origin" "$destination"
  git -C "$destination" checkout --quiet --detach "$revision"
  while IFS=$'\t' read -r entry submodule; do
    [[ "${entry%% *}" == 160000 ]] || continue
    if [[ ! -e "$origin/$submodule/.git" ]]; then
      printf 'Initialize the pinned submodule before building: %s\n' "$submodule" >&2
      return 1
    fi
    submodule_revision="${entry#* }"
    submodule_revision="${submodule_revision%% *}"
    prepare_release_source "$origin/$submodule" "$destination/$submodule" "$submodule_revision"
  done < <(git -C "$destination" ls-files --stage)
}

release=0
if [[ "${1:-}" == "release" ]]; then
  release=1
  shift
fi
pipeline="${1:-}"
case "$pipeline" in
  wifi|ethernet)
    shift
    ;;
  "" )
    if [[ "$release" -eq 1 ]]; then
      printf 'Release requires an explicit wifi or ethernet pipeline.\n' >&2
      exit 1
    fi
    pipeline="$(choose_pipeline)"
    ;;
  -h|--help)
    usage
    exit 0
    ;;
  *)
    printf 'Unknown pipeline: %s\n\n' "$pipeline" >&2
    usage >&2
    exit 1
    ;;
esac

if [[ ! -f "$BASE_SDKCONFIG" ]]; then
  printf 'Base sdkconfig not found: %s\n' "$BASE_SDKCONFIG" >&2
  exit 1
fi

overlay_file="${PROJECT_DIR}/sdkconfig.overlay.${pipeline}"
build_dir="${PROJECT_DIR}/build-${pipeline}"
if [[ "$release" -eq 1 ]]; then
  build_dir="${PROJECT_DIR}/build-release-${pipeline}"
fi
generated_sdkconfig="${build_dir}/sdkconfig.${pipeline}"

if [[ ! -f "$overlay_file" ]]; then
  printf 'Overlay file not found: %s\n' "$overlay_file" >&2
  exit 1
fi

if [[ $# -eq 0 ]]; then
  set -- build
fi

if [[ "$release" -eq 1 && ( $# -ne 1 || "$1" != "build" ) ]]; then
  printf 'Release mode supports build only.\n' >&2
  exit 1
fi

if [[ "$release" -eq 1 ]]; then
  if [[ ! "${RELEASE_SEQUENCE:-}" =~ '^[0-9]{10}$' ]] || \
     [[ "${RELEASE_SEQUENCE}" == "0000000000" ]]; then
    printf 'Release requires a positive ten-digit RELEASE_SEQUENCE.\n' >&2
    exit 1
  fi
  if [[ -z "${RELEASE_SIGNING_KEY:-}" || ! -f "$RELEASE_SIGNING_KEY" ]]; then
    printf 'Release requires a private RELEASE_SIGNING_KEY file.\n' >&2
    exit 1
  fi
  signing_key="$(realpath "$RELEASE_SIGNING_KEY")"
  project_real="$(realpath "$PROJECT_DIR")"
  if [[ "$signing_key" == "$project_real"/* || "$signing_key" == *'"'* || "$signing_key" == *$'\n'* ]]; then
    printf 'Signing key must be outside the project and have a safe path.\n' >&2
    exit 1
  fi
  source_revision="$(git -C "$PROJECT_DIR" rev-parse --verify HEAD)"
  if ! git -C "$PROJECT_DIR" diff --quiet --ignore-submodules=untracked "$source_revision" --; then
    printf 'Commit or set aside tracked source changes before building a signed release.\n' >&2
    exit 1
  fi
  export SNAPCLIENT_RELEASE_VERSION="s${RELEASE_SEQUENCE}-g${source_revision[1,12]}"
  if [[ "$pipeline" == "wifi" ]]; then
    export SNAPCLIENT_RELEASE_PROJECT_NAME="s3pcm5102a-p1-wifi"
  else
    export SNAPCLIENT_RELEASE_PROJECT_NAME="s3pcm5102a-p1-eth"
  fi
  release_lock="${build_dir}.lock"
  if ! mkdir "$release_lock"; then
    printf 'Another release build holds %s.\n' "$release_lock" >&2
    exit 1
  fi
  trap 'release_build_unlock' ZERR EXIT
  rm -rf "$build_dir"
  mkdir "$build_dir"
  build_source="$build_dir/source"
  prepare_release_source "$PROJECT_DIR" "$build_source" "$source_revision"
  release_overlay="$build_source/sdkconfig.overlay.$pipeline"
  release_base="$build_source/sdkconfig.defaults"
  release_config="$build_source/sdkconfig.release"
  assert_no_wifi_credentials "$release_base" "$release_overlay" "$release_config"
  merge_sdkconfig "$release_base" "$release_overlay" "$generated_sdkconfig"
  release_tmp="${generated_sdkconfig}.tmp"
  merge_sdkconfig "$generated_sdkconfig" "$release_config" "$release_tmp"
  mv "$release_tmp" "$generated_sdkconfig"
  printf 'CONFIG_SECURE_BOOT_SIGNING_KEY="%s"\n' "$signing_key" >> "$generated_sdkconfig"
  assert_release_config "$generated_sdkconfig"

  installed_idf="${IDF_PATH:-$DEFAULT_IDF_PATH}"
  idf_revision="$(git -C "$installed_idf" rev-parse --verify HEAD)"
  if ! release_checkout_clean "$installed_idf" "$idf_revision"; then
    printf 'Release requires a clean ESP-IDF checkout.\n' >&2
    exit 1
  fi
  build_idf="$build_dir/idf"
  prepare_release_source "$installed_idf" "$build_idf" "$idf_revision"
  unset EXTRA_CFLAGS EXTRA_CXXFLAGS EXTRA_CPPFLAGS SDKCONFIG_DEFAULTS EXTRA_COMPONENT_DIRS
  unset CFLAGS CXXFLAGS CPPFLAGS ASFLAGS LDFLAGS CMAKE_TOOLCHAIN_FILE
else
  build_source="$PROJECT_DIR"
  assert_no_wifi_credentials "$BASE_SDKCONFIG" "$overlay_file"
  merge_sdkconfig "$BASE_SDKCONFIG" "$overlay_file" "$generated_sdkconfig"
fi
ensure_idf_env

idf_command=idf.py
if [[ "$release" -eq 1 ]]; then
  # Activate the installed target's toolchain, then build with the pinned SDK.
  if ! release_checkout_clean "$installed_idf" "$idf_revision"; then
    printf 'ESP-IDF changed while activating the installed toolchain.\n' >&2
    exit 1
  fi
  export IDF_PATH="$build_idf"
  idf_command="$IDF_PATH/tools/idf.py"
  export PATH="$IDF_PATH/tools:$PATH"
  if [[ -d "$PROJECT_DIR/managed_components" ]]; then
    cp -RL "$PROJECT_DIR/managed_components" "$build_source/managed_components"
    python3 "$build_source/tools/release_inputs.py" "$build_source" "$source_revision" "$idf_revision" >/dev/null
  fi
fi

printf 'Pipeline: %s\n' "$pipeline"
printf 'Build dir: %s\n' "$build_dir"
printf 'Config: %s\n' "$generated_sdkconfig"
printf 'idf.py args: %s\n' "$*"

cd "$build_source"
"$idf_command" -B "$build_dir" -DSDKCONFIG="$generated_sdkconfig" "$@"
if [[ "$release" -eq 1 ]]; then
  assert_release_config "$generated_sdkconfig"
  if ! release_checkout_clean "$build_source" "$source_revision" ||
     ! release_checkout_clean "$IDF_PATH" "$idf_revision"; then
    printf 'Project or ESP-IDF inputs changed during the build.\n' >&2
    exit 1
  fi
  python3 "$build_source/tools/release_inputs.py" "$build_source" "$source_revision" "$idf_revision" \
    > "$build_dir/release-inputs.json.tmp"
  mv "$build_dir/release-inputs.json.tmp" "$build_dir/release-inputs.json"
fi
