#!/bin/bash

# Copyright 2026 Iguazio
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# Spark 4 counterpart of validate.sh. Local image checks that do not require
# a GPU.

set -euo pipefail

IMAGE="${1:?usage: validate-spark4.sh <image> [--cuda]}"
CUDA_MODE="${2:-}"

PINNED_CUDA_VERSION="12.8.1"
PINNED_CUDNN_VERSION="9.8.0.87-1"
PINNED_PIP_VERSION="26.3.1"
SPARK_CONNECT_SERVER_JAR="spark-connect_2.13-4.2.0.jar"
# Exact CUDA runtime package versions of the pinned CUDA base. The OS upgrade
# must not move them.
PINNED_CUDA_PACKAGES=(
  cuda-libraries-12-8:12.8.1-1
  cuda-cudart-12-8:12.8.90-1
  cuda-compat-12-8:570.124.06-0ubuntu1
  "libcudnn9-cuda-12:$PINNED_CUDNN_VERSION"
)
# Minimum Ubuntu package versions that fix the scanned CVEs.
MIN_PACKAGE_VERSIONS=(
  openssl:3.0.2-0ubuntu1.30
  libssl3:3.0.2-0ubuntu1.30
  libc6:2.35-0ubuntu3.19
  libc-bin:2.35-0ubuntu3.19
  locales:2.35-0ubuntu3.19
  apt:2.4.15ubuntu0.1
  libapt-pkg6.0:2.4.15ubuntu0.1
  dbus:1.12.20-2ubuntu4.3
  libdbus-1-3:1.12.20-2ubuntu4.3
  libsqlite3-0:3.37.2-2ubuntu0.8
  libbrotli1:1.0.9-2ubuntu0.1
)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
JAR_MANIFEST="$SCRIPT_DIR/jars-4.2.0.txt"

EXPECTED_BASE_JARS=(
  hadoop-client-api-3.5.0.jar
  hadoop-client-runtime-3.5.0.jar
)

[[ -f "$JAR_MANIFEST" ]] || { echo "missing JAR manifest: $JAR_MANIFEST" >&2; exit 1; }
EXPECTED_CONNECTOR_JARS=()
while read -r line || [ -n "$line" ]; do
  url="${line%%#*}"
  url="$(echo "$url" | tr -d '[:space:]')"
  [ -z "$url" ] && continue
  EXPECTED_CONNECTOR_JARS+=("$(basename "$url")")
done < "$JAR_MANIFEST"
[[ ${#EXPECTED_CONNECTOR_JARS[@]} -gt 0 ]] || { echo "no connector JARs listed in $JAR_MANIFEST" >&2; exit 1; }

run() {
  docker run --rm --platform linux/amd64 --entrypoint bash "$IMAGE" -c "$1"
}

# Prints "<package> <status> <version>" for each package, from one container.
# Fails if any package is unknown to dpkg.
package_status_versions() {
  run "dpkg-query -W -f='\${Package} \${db:Status-Status} \${Version}\n' $*"
}

echo "==> [$IMAGE] linux/amd64 architecture"
arch="$(docker inspect "$IMAGE" --format '{{.Os}}/{{.Architecture}}')"
[[ "$arch" == "linux/amd64" ]] || { echo "FAIL: unexpected architecture: '$arch'"; exit 1; }
uname_m="$(run 'uname -m')"
[[ "$uname_m" == "x86_64" ]] || { echo "FAIL: unexpected uname -m: '$uname_m'"; exit 1; }

echo "==> [$IMAGE] preserves the Spark entrypoint"
entrypoint="$(docker inspect "$IMAGE" --format '{{json .Config.Entrypoint}}')"
[[ "$entrypoint" == '["/opt/entrypoint.sh"]' ]] || { echo "FAIL: unexpected entrypoint: '$entrypoint'"; exit 1; }

echo "==> [$IMAGE] runs as the spark user"
whoami="$(run 'whoami')"
[[ "$whoami" == "spark" ]] || { echo "FAIL: expected spark user, got '$whoami'"; exit 1; }

echo "==> [$IMAGE] working spark-submit / Spark 4.2.0 / Scala 2.13"
spark_version="$(run '$SPARK_HOME/bin/spark-submit --version 2>&1')"
grep -q 'version 4.2.0' <<<"$spark_version" || { echo "FAIL: Spark is not version 4.2.0:"; echo "$spark_version"; exit 1; }
grep -q 'Scala version 2.13' <<<"$spark_version" || { echo "FAIL: Scala is not version 2.13:"; echo "$spark_version"; exit 1; }

echo "==> [$IMAGE] Temurin 25.0.4+7"
java_version="$(run 'java -version 2>&1')"
grep -Fq 'Temurin-25.0.4+7' <<<"$java_version" || { echo "FAIL: Java is not Temurin 25.0.4+7:"; echo "$java_version"; exit 1; }

echo "==> [$IMAGE] Hadoop 3.5.0"
for jar in "${EXPECTED_BASE_JARS[@]}"; do
  run "test -f \$SPARK_HOME/jars/$jar" || { echo "FAIL: missing jar $jar"; exit 1; }
done

echo "==> [$IMAGE] ${#EXPECTED_CONNECTOR_JARS[@]} connector JARs"
for jar in "${EXPECTED_CONNECTOR_JARS[@]}"; do
  run "test -f \$SPARK_HOME/jars/$jar" || { echo "FAIL: missing connector jar $jar"; exit 1; }
done

echo "==> [$IMAGE] no duplicate connector versions"
CONNECTOR_JAR_PREFIXES='^(hadoop-aws|hadoop-azure|hadoop-common|hadoop-gcp|aws-java-sdk-bundle|bundle|analyticsaccelerator-s3|wildfly-openssl|azure-storage|gcs-connector|jetty-util|jetty-util-ajax|spark-bigquery-with-dependencies(_[0-9]+\.[0-9]+)?)-'
duplicates="$(run 'ls "$SPARK_HOME/jars"' | grep -E "$CONNECTOR_JAR_PREFIXES" | sed -E 's/(_[0-9]+\.[0-9]+)?-[0-9][A-Za-z0-9._-]*\.jar$//' | sort | uniq -d)"
[[ -z "$duplicates" ]] || { echo "FAIL: duplicate connector artifacts:"; echo "$duplicates"; exit 1; }

echo "==> [$IMAGE] connector classes resolve"
for class in \
  org.apache.hadoop.fs.s3a.S3AFileSystem \
  org.apache.hadoop.fs.azurebfs.oauth2.WorkloadIdentityTokenProvider \
  org.apache.hadoop.fs.gs.GoogleHadoopFileSystem; do
  run "javap -classpath \"\$SPARK_HOME/jars/*\" '$class' >/dev/null" \
    || { echo "FAIL: connector class does not resolve: $class"; exit 1; }
done

echo "==> [$IMAGE] Python 3.11"
python_version="$(run 'python3 --version 2>&1')"
grep -q 'Python 3.11' <<<"$python_version" || { echo "FAIL: Python is not version 3.11: $python_version"; exit 1; }

echo "==> [$IMAGE] pip $PINNED_PIP_VERSION"
pip_module="$(run 'python3 -m pip --version 2>&1')"
pip_command="$(run 'pip --version 2>&1')"
[[ "$pip_module" == "pip $PINNED_PIP_VERSION from "* ]] || { echo "FAIL: pip is not version $PINNED_PIP_VERSION: $pip_module"; exit 1; }
[[ "$pip_command" == "$pip_module" ]] || { echo "FAIL: pip and python3 -m pip differ: '$pip_command' vs '$pip_module'"; exit 1; }

echo "==> [$IMAGE] patched OS packages"
packages=()
version_checks=""
for entry in "${MIN_PACKAGE_VERSIONS[@]}"; do packages+=("${entry%%:*}"); done
statuses="$(package_status_versions "${packages[@]}")" || { echo "FAIL: dpkg-query failed for: ${packages[*]}"; exit 1; }
for entry in "${MIN_PACKAGE_VERSIONS[@]}"; do
  package="${entry%%:*}"
  minimum="${entry#*:}"
  status="$(awk -v p="$package" '$1 == p {print $2}' <<<"$statuses")"
  installed="$(awk -v p="$package" '$1 == p {print $3}' <<<"$statuses")"
  [[ "$status" == "installed" ]] || { echo "FAIL: package $package is not installed: '$status'"; exit 1; }
  version_checks+="dpkg --compare-versions '$installed' ge '$minimum' || { echo '$package $installed is older than $minimum'; exit 1; }; "
done
version_failure="$(run "$version_checks")" || { echo "FAIL: $version_failure"; exit 1; }

echo "==> [$IMAGE] Spark Connect server JAR kept"
run "test -f \$SPARK_HOME/jars/$SPARK_CONNECT_SERVER_JAR" || { echo "FAIL: missing jar $SPARK_CONNECT_SERVER_JAR"; exit 1; }

echo "==> [$IMAGE] JVM app runs with spark.api.mode=connect"
connect_status=0
connect_output="$(docker run --rm --platform linux/amd64 --network none --hostname localhost \
  --entrypoint bash "$IMAGE" -c '"$SPARK_HOME/bin/spark-submit" --master "local[1]" \
    --conf spark.api.mode=connect --conf spark.ui.enabled=false \
    --class org.apache.spark.examples.sql.SimpleTypedAggregator \
    "$SPARK_HOME/examples/jars/spark-examples_2.13-4.2.0.jar"' 2>&1)" || connect_status=$?
if [[ "$connect_status" -ne 0 ]] || ! grep -q 'running typed maximum' <<<"$connect_output"; then
  echo "FAIL: spark.api.mode=connect JVM app failed (exit $connect_status):"
  tail -n 30 <<<"$connect_output"
  exit 1
fi

echo "==> [$IMAGE] PySpark job runs"
pyspark_job='
from pyspark.sql import SparkSession
spark = SparkSession.builder.getOrCreate()
try:
    result = spark.sparkContext.parallelize([1, 2], 1).map(lambda x: x + 1).collect()
    assert result == [2, 3], result
    print("PYSPARK_OK", flush=True)
finally:
    spark.stop()
'
pyspark_status=0
pyspark_output="$(docker run -i --rm --platform linux/amd64 --network none --hostname localhost \
  --entrypoint bash "$IMAGE" -c 'cat > /tmp/check.py && exec "$SPARK_HOME/bin/spark-submit" --master "local[1]" --conf spark.ui.enabled=false /tmp/check.py' \
  <<<"$pyspark_job" 2>&1)" || pyspark_status=$?
if [[ "$pyspark_status" -ne 0 ]] || ! grep -q '^PYSPARK_OK$' <<<"$pyspark_output"; then
  echo "FAIL: PySpark job failed (exit $pyspark_status):"
  tail -n 30 <<<"$pyspark_output"
  exit 1
fi

echo "==> [$IMAGE] spark home directory is writable"
passwd_entry="$(run 'getent passwd spark')"
grep -q ':/home/spark:' <<<"$passwd_entry" || { echo "FAIL: spark home is not /home/spark: '$passwd_entry'"; exit 1; }
run 'test -w /home/spark' || { echo "FAIL: /home/spark is not writable by spark"; exit 1; }

echo "==> [$IMAGE] \$SPARK_HOME ownership"
spark_home_owner="$(run 'stat -c %U:%G $SPARK_HOME')"
[[ "$spark_home_owner" == "spark:spark" ]] || { echo "FAIL: unexpected \$SPARK_HOME ownership: '$spark_home_owner'"; exit 1; }

echo "==> [$IMAGE] UTF-8 locale"
charmap="$(run 'locale charmap')"
[[ "$charmap" == "UTF-8" ]] || { echo "FAIL: expected UTF-8, got '$charmap'"; exit 1; }

if [[ "$CUDA_MODE" == "--cuda" ]]; then
  echo "==> [$IMAGE] CUDA_VERSION=$PINNED_CUDA_VERSION"
  cuda_env="$(docker inspect "$IMAGE" --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^CUDA_VERSION=' || true)"
  [[ "$cuda_env" == "CUDA_VERSION=$PINNED_CUDA_VERSION" ]] || { echo "FAIL: unexpected CUDA_VERSION: '$cuda_env'"; exit 1; }

  echo "==> [$IMAGE] NV_CUDNN_VERSION=$PINNED_CUDNN_VERSION"
  cudnn_env="$(docker inspect "$IMAGE" --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^NV_CUDNN_VERSION=' || true)"
  [[ "$cudnn_env" == "NV_CUDNN_VERSION=$PINNED_CUDNN_VERSION" ]] || { echo "FAIL: unexpected NV_CUDNN_VERSION: '$cudnn_env'"; exit 1; }

  echo "==> [$IMAGE] com.iguazio.cuda-version / com.iguazio.cudnn-version labels"
  cuda_label="$(docker inspect "$IMAGE" --format '{{index .Config.Labels "com.iguazio.cuda-version"}}')"
  [[ "$cuda_label" == "$PINNED_CUDA_VERSION" ]] || { echo "FAIL: unexpected com.iguazio.cuda-version label: '$cuda_label'"; exit 1; }
  cudnn_label="$(docker inspect "$IMAGE" --format '{{index .Config.Labels "com.iguazio.cudnn-version"}}')"
  [[ "$cudnn_label" == "$PINNED_CUDNN_VERSION" ]] || { echo "FAIL: unexpected com.iguazio.cudnn-version label: '$cudnn_label'"; exit 1; }

  echo "==> [$IMAGE] nvcc release 12.8"
  nvcc_version="$(run 'nvcc --version 2>&1')"
  grep -Fq 'release 12.8' <<<"$nvcc_version" || { echo "FAIL: CUDA toolkit is not 12.8: $nvcc_version"; exit 1; }

  echo "==> [$IMAGE] cuDNN 9 libraries present"
  run 'ldconfig -p | grep -q libcudnn.so.9' || { echo "FAIL: libcudnn.so.9 not found"; exit 1; }

  echo "==> [$IMAGE] CUDA runtime packages at the pinned versions"
  cuda_packages=()
  for entry in "${PINNED_CUDA_PACKAGES[@]}"; do cuda_packages+=("${entry%%:*}"); done
  cuda_statuses="$(package_status_versions "${cuda_packages[@]}")" || { echo "FAIL: dpkg-query failed for: ${cuda_packages[*]}"; exit 1; }
  for entry in "${PINNED_CUDA_PACKAGES[@]}"; do
    package="${entry%%:*}"
    expected="${entry#*:}"
    status="$(awk -v p="$package" '$1 == p {print $2}' <<<"$cuda_statuses")"
    installed="$(awk -v p="$package" '$1 == p {print $3}' <<<"$cuda_statuses")"
    [[ "$status $installed" == "installed $expected" ]] || { echo "FAIL: expected $package installed $expected, got '$status $installed'"; exit 1; }
  done
  run 'ldconfig -p | grep -q libcudart.so.12' || { echo "FAIL: libcudart.so.12 not found"; exit 1; }

  echo "==> [$IMAGE] Nsight Compute fully purged"
  run 'test ! -e /opt/nvidia/nsight-compute' || { echo "FAIL: /opt/nvidia/nsight-compute is present"; exit 1; }
  inventory="$(run "dpkg-query -W -f='\${db:Status-Abbrev} \${Package}\n'")" || { echo "FAIL: dpkg-query failed"; exit 1; }
  nsight_packages="$(grep 'nsight-compute' <<<"$inventory" | grep -v '^un ' || true)"
  [[ -z "$nsight_packages" ]] || { echo "FAIL: Nsight Compute packages not purged:"; echo "$nsight_packages"; exit 1; }

  echo "==> [$IMAGE] NVIDIA_VISIBLE_DEVICES=all"
  visible_devices="$(docker inspect "$IMAGE" --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^NVIDIA_VISIBLE_DEVICES=' || true)"
  [[ "$visible_devices" == "NVIDIA_VISIBLE_DEVICES=all" ]] || { echo "FAIL: unexpected NVIDIA_VISIBLE_DEVICES: '$visible_devices'"; exit 1; }

  echo "==> [$IMAGE] NVIDIA_DRIVER_CAPABILITIES=compute,utility"
  caps="$(docker inspect "$IMAGE" --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^NVIDIA_DRIVER_CAPABILITIES=' || true)"
  [[ "$caps" == "NVIDIA_DRIVER_CAPABILITIES=compute,utility" ]] || { echo "FAIL: unexpected NVIDIA_DRIVER_CAPABILITIES: '$caps'"; exit 1; }
fi

echo "==> [$IMAGE] all checks passed"
