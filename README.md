# lmcache-daos

**[LMCache](https://github.com/LMCache/LMCache) 의 KV cache 오프로딩 백엔드를
[DAOS](https://github.com/daos-stack/daos) 로 구현한 out-of-tree 커넥터.**

LMCache 의 `RemoteConnector` 인터페이스에 붙어, vLLM 이 계산한 KV 청크를 DAOS DFS
(`dfs_sys` API) 네임스페이스의 self-describing 파일 하나로 저장한다. dfuse 나 커널
VFS 를 거치지 않고 `libdfs` 를 ctypes 로 직접 호출한다.

vLLM·LMCache 상류를 고치지 않는다 — `plugin://` 스킴과 `remote_storage_plugins`
설정만으로 로드되는 플러그인이다.

## 특징

- **상류 무수정.** vLLM·LMCache 포크나 패치 없이 설정만으로 붙는다.
- **DAOS 네이티브 경로.** `dfs_sys_*` 직접 호출. Samba `vfs_daos` 와 같은 API 계열이다.
- **객체가 자기 자신을 기술한다.** `[prefix 8B][meta][payload]` 한 파일 = KV 청크 하나.
  read 시 별도 stat·index 조회가 없고 외부 메타 DB를 요구하지 않는다. 잘린 객체는
  read 시점에 판정해 miss 로 돌린다(오탐 hit 없음).
- **노드 경계를 넘는 재사용.** 한 노드가 넣은 KV 를 다른 노드가 그대로 hit 한다.
  vLLM 프로세스를 완전히 재시작해도 유지된다.
- **용량 관리 수단.** `list()`(readdir) + `remove_sync()`. `RemoteBackend.remove()` 가
  타는 원격 eviction 경로다(정책 자체는 미구현 — [현황과 한계](#현황과-한계)).
- **batched get/put.** 커넥터 API 수준 GET 2.4–3.5x, PUT 1.3–2.4x.
  `batched_contains` 는 실측 이득이 없어 의도적으로 미구현이다.
- **비블로킹.** blocking libdfs 호출은 스레드풀 executor 로 분리해 LMCache 의 asyncio
  루프를 막지 않는다.
- **튜닝 손잡이 노출.** DFS chunk / oclass / `rd_fac` 로 read 대역폭을 직접 조절한다.

측정 수치와 그 조건, 설계 근거는 [`doc/DESIGN-AND-VALIDATION.md`](doc/DESIGN-AND-VALIDATION.md)
에 있다.

### 모드별 성숙도

| 모드 | 상태 | 무엇을 뜻하나 |
|---|---|---|
| in-process (`DaosConnector`) | **지원** | stock DAOS 클라이언트로 동작. 설정 형식과 온디스크 포맷(v1)을 유지한다 |
| MP (`lmcache_daos.mp`) | **지원** | 위와 같음. 추가 빌드 없음 (vLLM·SGLang 1.0 MP 지원) |
| SGLang HiCache (`lmcache_daos.sglang_hicache`) | **지원** | stock SGLang `--hicache-storage-backend dynamic` 직결. LMCache 불필요, 추가 빌드 없음 |
| GDS (`DaosGdsBackend`) | ⚠️ **실험적(experimental)** | 아래 조건이 해소될 때까지 운영에 쓰지 말 것 |

GDS 를 실험적으로 두는 이유는 성능이 아니라 **의존성과 검증 범위**다.

- 상류에 병합되지 않은 DAOS 초안 브랜치(`theodore/b_cufile`)와 이 저장소의 패치 7개에
  의존한다. UCX·Mercury·libfabric 재빌드가 필요하고, 그중 libfabric 수정은 아직
  upstream 제출 전이다([`doc/upstream/`](doc/upstream/)). 즉 **배포 가능한 형태가 아니다.**
- 복제 컨테이너(`RP_2`/`RP_3`)에 GPU 소스로 쓰면 verbs 에서 실패한다(64 KiB 이상 update 마다
  서버 bulk GET 이 14 s 뒤 `HG_IO_ERROR`). S16·호스트 소스·인라인 4 KiB 는 정상.
- 검증은 **단일 GPU·단일 클라이언트**까지다. 이 경로의 가치 명제인 호스트 DRAM 절감
  (0.09 vs 1.8 B/B)은 다중 GPU 에서 의미가 커지는데 그 측정이 없다.
- 설정 키(`daosgds.*`)와 v2 포맷은 **하위 호환을 보장하지 않는다.**

성능 자체는 좋다 — 재시작 후 콜드 hit 가 pinned L1 warm hit 수준이다. 위 세 조건이
풀리면 지원 대상으로 올린다.

## 동작 방식

![lmcache-daos 소프트웨어 / 하드웨어 스택](doc/figures/fig1b_lmcache_daos_stack.png)

```
vLLM ─ LMCache ─ RemoteBackend ─(plugin:// 스킴)─ DaosConnector (connector.py)
                                                   └─ DfsSys ctypes 바인딩 (dfs_binding.py)
                                                        └─ libdfs dfs_sys_* → DAOS Array 객체(파일)
```

- **키 매핑**: `CacheEngineKey` → sha256 → DFS 경로 (flat)
- **객체 레이아웃**: `serde.py` — `[prefix 8B][header][payload]`
- **열거·삭제**: `dfs_sys_opendir/readdir/closedir`, `dfs_sys_remove_type`

## 요구사항

| 항목 | 버전 / 조건 |
|---|---|
| Python | 커넥터 자체는 ≥ 3.8. **실운영은 ≥ 3.10** — LMCache·vLLM 이 `requires_python >=3.10` 이고 LMCache 0.5.2 휠은 cp310–cp313 뿐이다 |
| LMCache | **v0.5.2, v0.5.5, v0.5.7.post1(MP 모드)** 에서 실측. v0.5.4 는 쓰는 API 가 0.5.5 와 같다(코드 비교, 미실측). vLLM 0.30 GPU 에서는 0.5.5 에 fused KV 패치 필요 — [CHANGELOG 0.2.0](CHANGELOG.md), 0.5.7.post1 은 소스 빌드 필요 — [하이브리드 어텐션 모델](#하이브리드-어텐션-모델-qwen38-등-mambalinear-attention-혼합) |
| vLLM | **≥ 0.26.0** |
| DAOS 클라이언트 | 2.8 / 2.9 (`libdaos`, `libdfs`), `daos_agent` 실행 중, **서버와 같은 버전** |
| DAOS 컨테이너 | `--type POSIX` |
| 백킹 디바이스 | **NVMe 권장** — ZFS zvol 풀에서는 DAOS 로드가 prefill 재계산보다 느려 캐시가 손해다 |

런타임 의존성 패키지는 없다. 시스템 `libdaos`/`libdfs` 를 ctypes 로 열고, LMCache 는
서빙 환경에 이미 있다고 가정한다. 런타임 박스에서 `pip show lmcache vllm` 으로 버전을
먼저 확인할 것 — 버전이 다르면 `connector.py` 의 API 배선과 아래 URL 규칙을 재확인해야
한다.

Rocky 9 처럼 시스템 `python3` 이 3.9 인 배포판에서는 커넥터만 설치·테스트(`test_serde.py`)는
되지만 LMCache 가 올라가지 않는다. `python3.11`/`python3.12` 로 venv 를 만들어 쓸 것.

### 모드별 추가 요구사항

| 모드 | 추가 빌드 | 추가 런타임 요구 |
|---|---|---|
| **in-process** (`DaosConnector`) | 없음 | stock DAOS 클라이언트 |
| **MP** (`lmcache_daos.mp`) | 없음 | 위와 같음 + 별도 MP 캐시 서버 프로세스 |
| **GDS** (`lmcache_daos.gds_backend`) | **필요** — DAOS 초안 트리 + 패치 7개, UCX·Mercury·libfabric 재빌드 | CUDA-enabled libfabric, nvidia **open** 커널 모듈, gdrcopy, replicated oclass 컨테이너 |

## 설치

### 1. DAOS 클라이언트

이 커넥터는 `libdaos`/`libdfs` 를 ctypes 로 열기 때문에 클라이언트가 먼저 있어야 한다.
없으면 `OSError: libdaos.so: cannot open shared object file` 로 즉시 실패한다.

```bash
# upstream 배포 — EL8/EL9 동일 레이아웃. 릴리스는 v2.8 까지 올라와 있다
curl -so /etc/yum.repos.d/daos.repo \
    https://packages.daos.io/v2.8/EL9/packages/x86_64/daos_packages.repo
dnf -y --allowerasing install daos-client mercury-libfabric   # 아래 주의 참조
#   C 산출물(shim, tests/*.c)을 빌드하려면 daos-devel 도 필요하다

cp <your>/daos_agent.yml /etc/daos/    # access_points, transport_config, fabric_ifaces
mkdir -p /var/run/daos_agent           # ★ 없으면 소켓 bind 실패
systemctl start daos_agent             # 또는 daos_agent -o /etc/daos/daos_agent.yml

daos pool query <pool>                 # 확인
python3 -c "import ctypes; ctypes.CDLL('libdfs.so')"   # 커넥터가 보는 것과 같은 검사
```

- **버전은 서버와 맞춘다.** 클라이언트가 서버보다 앞서면 wire 호환이 깨진다. 이 저장소의
  측정에 쓴 `2.9.100` 은 upstream 배포가 아니라 소스 빌드다 — 릴리스 RPM 은 v2.8 까지다.
- **`--allowerasing` 이 필요한 이유**는 DAOS 가 `libisa-l_crypto`·`mercury` 를 자기 버전으로
  올리려 하고, MLNX OFED 등이 깔아둔 구버전 `-devel` 패키지와 충돌하기 때문이다. EL9 에서
  `dnf install --assumeno daos-client` 로 확인한 트랜잭션은 `daos-client`+`daos` 설치,
  `libisa-l_crypto`/`mercury*` 업그레이드, `libisa-l_crypto-devel` 제거였다.
- `daos_agent.yml` 의 `fabric_ifaces.domain` 은 **포트 접미사까지** 필요하다
  (`mlx5_0` 이 아니라 `mlx5_0:1`). 접미사 없이 주면 클라이언트가
  `ucp_init() failed (No such device)` 로 죽는다.
- **`mercury-libfabric` 를 같이 깔아야 한다.** 이 패키지가 `libna_plugin_ofi.so` 를 준다.
  호스트에 `mercury-ucx` 만 이미 깔려 있으면 dnf 는 `mercury` 만 올리고 ofi 플러그인을
  넣지 않으며, 그러면 **`ofi+*` provider 가 전부 사라진다.** 증상은
  `daos_agent net-scan` 에 `ucx+*` 만 나오고 클라이언트가
  `no fabric interfaces found with provider ofi+tcp`(또는 `ofi+verbs;ofi_rxm`) 로 실패하는 것이다.
  설치 후 `daos_agent -o /etc/daos/daos_agent.yml net-scan` 으로 서버 provider 가 목록에
  있는지 먼저 확인할 것.
- **`daos-devel` 이 없으면 C 코드가 빌드되지 않는다.** `shim/daos_evshim.c` 와
  `tests/*.c` 는 `daos.h` 를 include 하므로 클라이언트만 깐 상태에서는
  `fatal error: daos.h: No such file or directory` 가 난다.
- `daos` CLI 는 **에이전트가 있는 클라이언트에서** 실행한다. 서버 노드에서는
  `daos_eq_lib_init` 이 `DER_HG` 로 실패하고, 그쪽에서 도는 것은 `dmg` 다.
- 측정 당시 쓴 RPM 스냅샷은 [`deploy/env/daos-repo.listing.txt`](deploy/env/daos-repo.listing.txt)
  에 있다 — **EL8 / 2.8.0 목록**이므로 EL9 호스트에는 그대로 쓸 수 없다.
- 컨테이너 안에서 서빙한다면 호스트 `/usr/lib64` 를 통째로 bind-mount 하지 말 것(glibc
  충돌로 죽는다). 필요한 라이브러리만 골라 모으는 방법은
  [`deploy/README.md`](deploy/README.md) §4 에 있다.

### 2. 커넥터 패키지

```bash
git clone https://github.com/gluesys/lmcache-daos.git
cd lmcache-daos
pip install .          # 개발 설치는 pip install -e .
```

빌드 산출물이 필요한 컴포넌트는 없다. 순수 파이썬 패키지(`lmcache_daos`,
`lmcache_daos.mp`)이고, in-process 모드와 MP 모드는 이것으로 끝이다. GDS 모드만
별도 빌드가 필요하다 ([아래](#gds-모드-gpu-direct)).

```bash
python3 tests/test_serde.py    # DAOS 없이 되는 확인 — 프레이밍 로직
```

### 3. 선택 — `daos_event_t` ABI shim

event queue 경로는 현재 미사용이므로 PoC 에는 필요 없다. 제품화 시에는 구조체 크기를
C 쪽에서 가져오는 편이 안전하다:

```bash
dnf -y install daos-devel      # daos.h — 없으면 컴파일 실패
gcc -O2 -fPIC -shared -o libdaos_evshim.so shim/daos_evshim.c -ldaos
export DAOS_EVSHIM_PATH=$PWD/libdaos_evshim.so

# 확인: shim 경유 크기 조회 + canary + negative control
DAOS_TEST_POOL=<pool> DAOS_TEST_CONT=<cont> python3 tests/test_event_abi.py
```

## 사용법 (in-process 모드)

### 1. DAOS 컨테이너 준비

```bash
daos cont create <pool> <container> \
    --type POSIX --file-oclass=S16 --chunk-size=4194304 --properties=rd_fac:0
```

`--chunk-size=4194304`(**4 MiB**)가 성능의 대부분을 결정한다. 기본 1 MiB 는 per-chunk
RPC 오버헤드로 read 를 크게 떨어뜨린다. 대략 `파일크기 ÷ 랭크당 타깃수` 를 목표로
한다. oclass·복제 계수는 read 성능에 영향이 없었다.

### 2. LMCache 설정

[`examples/lmcache_daos.yaml`](examples/lmcache_daos.yaml) 을 복사해서 쓴다:

```yaml
chunk_size: 256
remote_url: "plugin://daos/<pool>/<container>"
remote_serde: "naive"
remote_storage_plugins: ["daos"]
extra_config:
  remote_storage_plugin.daos.module_path: lmcache_daos.connector
  remote_storage_plugin.daos.class_name: DaosConnector
```

### 3. 실행

```bash
export PYTHONHASHSEED=0                              # 필수 — 아래 참고
export LMCACHE_CONFIG_FILE=examples/lmcache_daos.yaml
vllm serve <model> --kv-transfer-config '{"kv_connector":"LMCacheConnectorV1","kv_role":"kv_both"}'
```

컨테이너 이미지·bind mount·런처를 포함한 실제 기동 예시는
[`deploy/launchers/`](deploy/launchers/) 와 [`deploy/README.md`](deploy/README.md) 에 있다.

### URL 규칙 (중요)

LMCache 는 out-of-tree `RemoteConnector` 를 `DynamicConnectorAdapter` 로 자동 래핑하고,
그 어댑터의 스킴은 `plugin://<plugin_type>` 이며 `can_parse()` 는 `startswith()` 검사다.
따라서:

```
plugin://<plugin_name>/<pool>/<container>[?sys=<sysname>]
```

- **`daos://<pool>/<container>` 는 동작하지 않는다.** 어떤 어댑터에도 매칭되지 않아
  `CreateConnector` 가 `No adapter found for URL: daos://...` 로 실패한다.
- 어댑터는 생성자에 `url` 을 넘기지 않으므로, 커넥터는 대상 pool/container 를
  `config.remote_url` 에서 얻는다.
- 플러그인명은 `{type}` 또는 `{type}.{instance}` 형식이다(`daos.nvme` 처럼 인스턴스
  분리 가능 — 스킴에는 `.` 앞부분만 쓰인다).

### `PYTHONHASHSEED` 고정 (필수)

프로세스·노드 간 캐시 공유에는 `PYTHONHASHSEED` 를 고정해야 한다. LMCache 가 vLLM 의
해시 함수를 못 불러오면 Python builtin `str` hash 로 폴백하고, 이 해시는 프로세스마다
salt 가 달라 **같은 prompt 가 다른 청크 키를 만든다**. 결과적으로 재시작 후 hit 이 0 이
된다. 엔진 기동 **전에** 설정하고, cross-node 구성에서는 모든 노드에 동일 값을 줄 것.

그 밖의 실환경 함정(libdfs 규칙, `DER_NOSPACE`, vLLM 프로세스 누수, FlashInfer JIT 등)은
[`doc/DESIGN-AND-VALIDATION.md`](doc/DESIGN-AND-VALIDATION.md) 의 "운영 주의사항" 절에
정리돼 있다.

## 다른 동작 모드

위의 in-process `DaosConnector` 가 기본 경로다. 같은 저장소에 두 개의 다른 데이터 평면이
더 있고, **MP 는 추가 빌드가 없고 GDS 만 컴파일이 필요하다.** GDS 는 실험적이다
([모드별 성숙도](#모드별-성숙도)).

### MP 모드 (multiprocess)

별도 프로세스의 LMCache 캐시 서버가 L1(pinned CPU)과 L2 를 소유하고, DAOS 는
`RemoteConnector` 가 아니라 `L2AdapterInterface`(eventfd 기반 비동기 배치 계약)로 붙는다.
여러 vLLM 인스턴스가 한 캐시 서버를 공유할 수 있다.

**빌드**: 없다. `pip install .` 로 들어가는 `lmcache_daos.mp` 가 전부이고, DAOS 요구사항은
in-process 와 같다(stock 클라이언트).

**실행** — 한 호스트에서 두 프로세스를 띄운다:

```bash
# 1) 캐시 서버 (L1 + DAOS L2 어댑터). 어댑터 타입 "daos" 는 우리 엔트리포인트가 등록한다
python3 -m lmcache_daos.mp.server --host localhost --port 5555 --chunk-size 256 \
    --l1-size-gb 100 --eviction-policy LRU \
    --max-gpu-workers 4 --max-cpu-workers 8 \
    --l2-adapter '{"type":"daos","pool":"<pool>","container":"<cont>","root":"/mp","workers":8}'

# 2) 포트가 열린 뒤 vLLM
vllm serve <model> --kv-transfer-config '{"kv_connector":"DaosMPConnector",
  "kv_connector_module_path":"lmcache_daos.mp.vllm_connector","kv_role":"kv_both",
  "kv_connector_extra_config":{"lmcache.mp.host":"tcp://localhost","lmcache.mp.port":5555}}'
```

알아둘 것:

- **`LMCACHE_CONFIG_FILE` 을 쓰지 않는다.** MP 모드의 설정은 서버 인자다.
- **`kv_connector` 이름이 `DaosMPConnector` 인 이유**는 DAOS 와 무관하다. vLLM 0.18 은
  등록된 `LMCacheMPConnector` 를 `kv_connector_module_path` 보다 먼저 해석해 번들된 낡은
  사본을 집고 `ZMQError: Invalid argument (addr='t')` 로 죽는다.
  `lmcache_daos/mp/vllm_connector.py` 는 LMCache 자신의 커넥터를 등록되지 않은 이름으로
  다시 노출해 이를 우회한다.
- **키 네임스페이스가 in-process 와 호환되지 않는다.** MP 모드는 서버가 blake3 로 토큰
  해시를 계산한다. `root`(위 예의 `/mp`)로 컨테이너 안에서 분리해 두는 것이 안전하다.
- 파일 프레이밍도 다르다 — fs 어댑터처럼 **raw 페이로드만** 쓰고 절단 판정은 크기 비교로
  한다(`verify_size`).
- **삭제는 지연 삭제다**(`delete_grace_s`, 기본 10 초). 다른 캐시 서버가 객체를 지우는
  순간과 읽기가 겹치면 DAOS 는 요청한 길이를 전부 돌려주면서 1 MiB 조각을 0 으로 채운다
  (읽기가 조각별 fetch 이고 스냅샷이 없어서다. 2.8.0·2.8.1, 복제 여부 무관).
  **방금 쓴 객체에서만 관찰됐다**: 쓴 지 1 초 미만이면 겹친 읽기 약 1,000 회에 1 회,
  1 초면 약 3,000 회에 1 회, 3 초 이상은 28,800 회 중 0 회(해태, 나이마다 같은 쓰기
  부하). 나이가 왜 영향을 주는지는 밝히지 못했다. eviction 은 보통 그보다 훨씬 오래된
  객체를 지우므로 좁은 경우지만, 나면 틀린 내용이 hit 으로 들어오고 막는 비용이 load
  경로에 없다. 그래서 `delete()` 는 객체를 `<root>/.trash` 로 **이름만 바꾸고**, 유예가
  지난 뒤 회수 스레드가 지운다. 읽던 쪽은 끝까지 온전히 읽고, 이후 여는 쪽은 miss 다.
  해태 실측(어댑터 2개, 방금 store 한 키로 load 와 delete 경쟁): 바로 지우면 4,800 회 중 틀린 hit 2~4 건,
  지연 삭제는 19,200 회 중 0 건, load 처리량 차이 없음.
  - 공간은 유예 시간만큼 늦게 돌아온다. 휴지통 항목 이름에 시각이 들어 있어 어느 서버든
    (재시작한 서버도) 기한이 지난 것을 치운다.
  - **같은 `root` 를 쓰는 모든 서버가 이 버전이어야 한다.** 한 대라도 바로 지우면 나머지
    서버의 읽기가 다시 위험해진다. 운영자가 캐시 디렉터리를 직접 지우는 것도 같다.
  - `rank_guard` 에는 적용되지 않는다.
- `verify_checksum`(기본 끔): 페이로드 뒤에 16바이트 트레일러(표식·CRC-32·길이)를 붙이고
  CRC 가 맞을 때만 hit 으로 한다. 외부에서 직접 지울 수 있는 컨테이너용. load 처리량
  −3 ~ −35 %(16 ~ 1 스레드, zlib-ng 기준). 두 레이아웃은 크기가 달라 같은 `root` 의 서버는
  값이 같아야 한다.
- 기동 시 모든 타깃에 SX 프로브로 연결을 미리 맺는다(`probe_chunks`, 기본 64). 이것이
  없으면 store 직후 첫 대용량 load 가 ~15 s 멈추는 현상이 난다.

#### 하이브리드 어텐션 모델 (Qwen3.8 등 Mamba/linear-attention 혼합)

full attention 층과 Mamba(linear attention) 층이 섞인 모델은 **MP 모드로만** 동작한다
(in-process `LMCacheConnectorV1` 경로는 A100 실측에서 동작하지 않았다). 다음 조건을 모두
지켜야 한다(Qwen3.8-27B INT4, vLLM 0.30.0, A100 80GB·RTX A6000 실측):

| 조건 | 값 / 이유 |
|---|---|
| 커넥터 | `LMCacheMPConnector`(vLLM 0.30 은 설치된 LMCache 의 커넥터로 위임) 또는 위 `DaosMPConnector` |
| vLLM 인자 | `--enable-prefix-caching` 와 `--mamba-cache-mode=align` **둘 다 필수.** align 모드에서만 Mamba 상태가 블록 끝마다 남아 청크 단위로 저장·복원된다. LMCache 커넥터의 기동 검사(`validate_mamba_step_alignment`)는 align 일 때만 돌고 이 둘의 유무는 보지 않으므로 직접 확인할 것 |
| `--max-num-batched-tokens` | 블록 크기 이상. align 모드에서 이보다 작으면 커넥터가 기동 시 `ValueError` 로 거부한다 |
| `--chunk-size` | **vLLM 블록 크기의 배수.** 블록 크기는 KV dtype 과 MTP 에 따라 바뀐다: bf16 784, FP8 1568(MTP 를 켜면 800, 1600 — 단 위 MTP 주의). 엔진 로그의 block size 를 보고 정한다 |
| `--l1-size-gb` | **요청 하나의 KV 전체보다 커야 한다.** L2 에서 읽은 청크는 L1 을 거쳐 GPU 로 가므로, 작으면 load 가 reserve 단계에서 실패해 재계산된다. Qwen3.8-27B 는 청크(800 토큰)당 203 MiB, 32K 요청이 7.9 GiB |
| GPU 가 SM80(A100·A6000) | `--attention-backend=TRITON_ATTN --kv-cache-dtype=bfloat16`. SM80 은 FP8 KV 를 못 쓰고, FlashInfer 즉석 빌드 경로는 KV 복원 시 출력이 깨진다(A100 실측) |
| MTP(추측 디코딩) | **LMCache 와 함께 쓰지 말 것** — 아래 참고 |
| LMCache | **0.5.7 이상 권장** — 아래 참고 |

**MTP 를 켜면 KV 복원 응답이 틀린다 (LMCache 0.5.5, 0.5.7.post1 모두).** chunk 800·MTP 3 에서
4321/16321/32321 토큰 프롬프트를 L2 또는 GPU 적중으로 복원하면 콜드 계산과 응답이 매번 다르다
(27/27). 0.5.7 의 4321 토큰은 `duct Register Register …` 같은 쓰레기 출력이다. 같은 0.5.7 에서
**LMCache 를 빼고 MTP 만**(vLLM prefix cache) 쓰거나, **MTP 를 끄고 LMCache 만**(chunk 784) 쓰면
모두 콜드와 글자까지 같다 — 조합에서만 깨진다. 상류에 열린 이슈
[LMCache#5675](https://github.com/LMCache/LMCache/issues/5675)(Qwen3.8-27B + MTP, 같은 `Register`
반복)와 같은 증상이다. MTP 는 마지막 전체 블록과 꼬리를 한 prefill step 으로 합쳐 그 블록 끝의
recurrent state 를 쓰지 않는데, 그 청크가 저장되고 다시 읽힌다(서버 로그상 관찰, 근본 원인은 상류
미해결). 상류 수정 [#5004](https://github.com/LMCache/LMCache/pull/5004)(0.5.7 포함)는 vLLM 0.30
에서 이 경우를 막지 못한다. **하이브리드 모델에 LMCache 를 붙일 때는 MTP 를 끈다.**

0.5.5 는 여기에 더해 길이가 청크의 배수인 프롬프트가 전부 적중하면 마지막 토큰을 Mamba 상태에
두 번 적용한다([#5249](https://github.com/LMCache/LMCache/pull/5249), 0.5.7 에서 수정). 0.5.7 은 그
대가로 그 경우 마지막 청크를 재계산한다(4K +0.4 s, 32K +0.8 s, 길이가 배수일 때만).

**LMCache 0.5.5/0.5.6 은 vLLM prefix cache 적중에도 L2 를 통째로 읽는다.** 스케줄러가
lookup 을 항상 토큰 0 부터 내고 서버는 vLLM 이 GPU 에 가진 범위를 모르기 때문이다.
`--l2-store-policy skip_l1` 이면 L1 에도 남지 않아 같은 요청을 다시 보내도 매번 L2 읽기를
기다린다. 상류 [LMCache#5383](https://github.com/LMCache/LMCache/pull/5383)(0.5.7 부터)이
vLLM 적중 구간을 lookup 에서 빼 이를 고쳤다. RTX A6000, DAOS 4 rank, chunk 800, 청크 배수가 아닌
길이에서 GPU 적중 TTFT(저장소 적중은 두 버전이 같다):

| 프롬프트 | 0.5.5 | 0.5.7.post1(소스 빌드) |
|---|---|---|
| 4321 | 0.33 s | 0.26 s |
| 16321 | 0.64 s | 0.34 s |
| 32321 | 1.05 s(그중 L2 0.61 s) | 0.46 s(L2 0.02 s) |
 0.5.7 은 L2 어댑터에 `get_memory_tags()` 를 추상 메서드로
추가했고 이 저장소의 어댑터는 그것을 구현한다.

**0.5.7.post1 PyPI 휠의 `cuda_ops` 는 torch 2.13(vLLM 0.30 의 torch)과 링크되지 않는다**
(`undefined symbol: _ZN3c104cuda19CUDAErrorLogCaptureC1Ev`). 서버는 기동하지만
`lmcache.cuda_ops compiled extension not found; CudaDeviceOps stays on the torch baseline`
경고와 함께 L1↔GPU 전송이 torch 기본 경로로 떨어져 32K 회수가 0.003 s → 0.41 s 가 된다.
vLLM 0.30 과 쓸 때는 소스 빌드한다:

```bash
pip install "vllm==0.30.0" "lmcache==0.5.7.post1"            # 의존성(이 휠의 cuda_ops 는 덮어쓴다)
pip install ninja setuptools_scm wheel grpcio-tools            # grpc_tools 가 없으면 빌드 실패
# venv 의 pip CUDA 는 판이 섞여 있다(nvcc 13.5, 런타임 헤더 13.0 → CCCL 이 "incompatible" 로 거부).
# torch cu130 과 같은 13.0 툴체인을 따로 받고, torch 헤더가 찾는 라이브러리 헤더는 venv 와 같은 판으로.
T=/opt/cu130; H=/opt/cu130hdr                                   # pip --target 은 기존 nvidia/ 에 합치지 않아 둘로 나눈다
pip install --target $T "nvidia-cuda-nvcc==13.0.*" "nvidia-cuda-crt==13.0.*" "nvidia-nvvm==13.0.*" \
    "nvidia-cuda-runtime==13.0.*" "nvidia-cuda-cccl==13.0.*"
pip install --target $H --no-deps nvidia-cublas==<venv 판> nvidia-cusparse==<venv 판> \
    nvidia-cusolver==<venv 판> nvidia-curand==<venv 판> nvidia-cufft==<venv 판> nvidia-cudss-cu13
ln -s libcudart.so.13 $T/nvidia/cu13/lib/libcudart.so          # -lcudart 용 이름
export CUDA_HOME=$T/nvidia/cu13 PATH=$T/nvidia/cu13/bin:$PATH CPATH=$H/nvidia/cu13/include \
       MAX_JOBS=8 TORCH_CUDA_ARCH_LIST="8.0;8.6;9.0"
pip install --no-build-isolation --no-deps --force-reinstall --no-binary lmcache "lmcache==0.5.7.post1"
python -c "import lmcache.cuda_ops"                            # ImportError 가 없어야 한다
```

`<venv 판>` 은 `pip list | grep nvidia-` 로 확인한다.

컨테이너 하나에서 두 프로세스를 관리하는 예시는
[`deploy/launchers/run_vllm_mp_c5.sh`](deploy/launchers/run_vllm_mp_c5.sh),
두 vLLM 인스턴스가 한 서버를 공유하는 예시는 `run_vllm_mp2_c5.sh` 다.
설계·계약·측정 결과는 [`doc/MP-MODE-PLAN.md`](doc/MP-MODE-PLAN.md) 와
[`deploy/README.md`](deploy/README.md) §11 에 있다.

### SGLang HiCache (`dynamic` 백엔드)

SGLang 1.0+ 에서 LMCache 프로세스 없이 HiCache L3 로 DAOS 를 직접 붙이는 경로다
(`lmcache_daos/sglang_hicache.py`). `dfs_binding.py` 만 사용하며 SGLang 상류를 수정하지
않는다.

```bash
export PYTHONHASHSEED=0
python3 -m sglang.launch_server \
    --model-path <model> --page-size 256 \
    --enable-hierarchical-cache --hicache-size 8 \
    --hicache-host-memory-mode buffer_only \
    --hicache-write-policy write_through \
    --hicache-mem-layout page_first_direct \
    --hicache-storage-prefetch-policy wait_complete \
    --hicache-storage-backend dynamic \
    --hicache-storage-backend-extra-config '{
        "backend_name": "daos",
        "module_path": "lmcache_daos.sglang_hicache",
        "class_name": "DaosHiCacheStorage",
        "interface_v1": 1,
        "pool": "<pool>",
        "container": "<cont>",
        "root": "/sgl-hicache",
        "workers": 16
    }'
```

- **워킹셋 > 호스트 DRAM 이면 `--hicache-host-memory-mode buffer_only` 를 권장한다.**
  기본 `cache` 모드는 저장과 prefetch 가 호스트 L2 용량(prefetch 한도 0.5×)에 묶인다.
- `page_first` / `page_first_direct` 에서는 SGLang pinned `HostKVCache` 페이지(하이브리드
  모델의 `MambaPoolHost` 다중 세그먼트 포함)와 DAOS 사이에 중간 복사 없이 직접 I/O 한다.
- **용량 상한·축출·지연 삭제(선택)**: `extra_config` 에 `max_capacity_gb`(또는 `max_capacity_bytes`,
  기본 `0` = 무제한), `eviction_policy`(`"s3fifo"` 기본 / `"lru"`), `eviction_low_water`(기본 `0.9`),
  `delete_grace_s`(기본 `10.0`, `<ns_dir>/.trash` 지연 삭제 후 회수), `scan_on_start`(기본 `true`,
  기동 시 기존 객체 회계)를 지정할 수 있다. MP 모드와 동일하게 `.trash` 지연 삭제를 쓰므로
  읽기 중 객체가 즉시 제거되지 않으며, 같은 네임스페이스를 공유하는 모든 작성자가 지연 삭제를
  유지해야 한다.
- **rank_guard 장애 격리(선택)**: `rd_fac=0` / `self_heal:none` 비-POSIX 컨테이너에서는
  `extra_config` 에 `"rank_guard": true` 를 켜면 DFS 대신 `GuardedKV` / `S1BucketStore` 경로
  (요청별 데드라인·rank별 서킷 브레이커·프라이빗 바운스 버퍼)로 동작해, 서버 노드 중단 시
  호스트 KV 풀 오염이나 워커 교착 없이 해당 rank 샤드만 miss 로 감쇄한다. 세부 튜닝 키는
  MP 어댑터와 동일한 `guard_buckets`, `guard_deadline`, `guard_write_deadline`, `guard_min_bw`,
  `guard_max_open`, `guard_oclass`, `guard_relocate`, `guard_relocate_budget_gb`,
  `guard_space_poll`, `guard_admit_new_at`, `guard_admit_all_at`, `guard_punch_hold`,
  `guard_bounce_max_gb` 를 지원한다(`rank_guard` 에서는 `delete_grace_s` 와 `scan_on_start` 가
  적용되지 않는다).
- `lmcache_daos.mp.server` 도 LMCache 0.5.9 + SGLang `--enable-lmcache` 로 동작하지만,
  SGLang 1.0.0 과 LMCache 0.5.9 간 `grpcio`/`protobuf`/`opentelemetry`/`numpy` 의존성 충돌이
  있고 동시 부하(`C=8`, 17.25 GB / 8 GB DRAM)에서도 HiCache `buffer_only` 가 더 빠르다
  (wall 2.55 s 대 3.17 s, p95 781 ms 대 1161 ms, DAOS 읽기 12.44 GB/s).

### GDS 모드 (GPU-direct) — ⚠️ 실험적

> 상류 미병합 DAOS 초안 + 미제출 패치에 의존하고, 복제 컨테이너 쓰기에 알려진 결함이
> 있으며, 검증은 단일 GPU 까지다. 운영에 쓰지 말 것 — 근거는
> [모드별 성숙도](#모드별-성숙도).

`dfs_read_gpu`/`dfs_write_gpu` 로 KV 청크를 DAOS ↔ GPU 메모리에 직접 읽고 쓴다. 호스트
DRAM 이 데이터 경로에서 빠진다. LMCache 의 `RemoteConnector` 가 아니라 storage plugin
(`DaosGdsBackend`)으로 붙고, 온디스크 포맷은 v2(`serde_v2`, `[4 KiB 헤더 페이지][payload]`)다.

**여기만 빌드가 필요하다.** upstream DAOS 초안(`theodore/b_cufile`)은 그대로는 빌드조차
되지 않아 이 저장소의 패치 7개가 필요하다. 서버에는 CUDA 가 필요 없고, **stock 서버를
그대로 두고 클라이언트만 교체해도 동작한다**(Phase 1 확인).

```bash
# 0) 초안 브랜치 + 서브모듈 (raft 서브모듈 없이 클론하면 빌드가 깨진다)
git clone -b theodore/b_cufile --recurse-submodules \
    https://github.com/daos-stack/daos daos-gds

# 1) DAOS 트리 패치
gpudirect/apply-patches.sh daos daos-gds

# 2) 서버 빌드 (CUDA 불필요)
cd daos-gds && scons --jobs "$(nproc)" --config=force --build-deps=yes \
    install PREFIX=/opt/daos-gds

# 3) GPU 클라이언트 빌드
scons --jobs "$(nproc)" --config=force --build-deps=yes install \
    BUILD_GPU_DIRECT=yes PREFIX=/opt/daos-gds-gpu BUILD_ROOT=$PWD/build-gpu

# 4) 상류 패치(UCX·Mercury·libfabric) → 세 컴포넌트만 수동 재빌드
../gpudirect/apply-patches.sh deps daos-gds "$PWD/build-gpu"
```

**순서를 지켜야 한다.** `scons --build-deps=yes` 는 prereq git 트리에 `git reset --hard`
를 하므로, 4단계 뒤에 scons 를 다시 돌리면 세 패치가 **조용히 사라진다** — 빌드는 성공하고
런타임에 `ucp_mem_map()` 이 `-EINVAL` 을 낼 뿐이라 알아채기 어렵다. libfabric 은
`--with-cuda` 로 재configure 해야 dmabuf 경로가 살아난다.

빌드 호스트에 필요한 CUDA 패키지(GPU 는 불필요 — 서버 노드에서 빌드해도 된다):

```
cuda-cudart-devel-13-3   cuda-driver-devel-13-3   cuda-nvcc-13-3   cuda-nvml-devel-13-3
```

gdrcopy 는 배포 repo 에 없어 소스 빌드가 필요하다
(`make CUDA=/usr/local/cuda prefix=/usr/local lib lib_install`).

**런타임 요구사항** (하나라도 빠지면 GPU 버퍼 등록이 실패한다):

- **nvidia open 커널 모듈** (`kmod-nvidia-open-dkms`). closed 모듈은 dma-buf export 를
  거부한다 — `DMA-BUF is not supported on this GPU` 가 그 증상이다.
- 클라이언트에 **`libcudart.so.13` 과 `libgdrapi.so.2`** 가 있어야 한다(UCX 를 빌드한
  호스트에만 있으면 안 된다).
- **replicated oclass 컨테이너.** 초안은 EC 객체에 `-DER_NOTSUPPORTED` 를 낸다:
  `daos cont create <pool> <cont> --type POSIX --oclass=RP_2G1 --dir-oclass=RP_2G1 --file-oclass=RP_2G1`
- 에이전트 fabric domain 에 **포트 접미사**(`mlx5_0:1`).
- env: `LMCACHE_DAOS_LIBDIR=/opt/daos-gds-gpu/lib64`, `D_MEM_DEVICE=1`, `D_GPU_DIRECT=1`,
  `LD_LIBRARY_PATH` 선두에 CUDA libfabric(`/opt/ofi-cuda/lib64`), `--ulimit nofile=65536`.
- `peermem` 은 불필요하다(DOCA 3.4 에서는 적재 자체가 불가능하다).

**LMCache 설정**:

```yaml
chunk_size: 256
local_cpu: false                 # CPU 백엔드는 allocator 로만 쓴다
storage_plugins: ["daosgds"]
extra_config:
  storage_plugin.daosgds.module_path: lmcache_daos.gds_backend
  storage_plugin.daosgds.class_name: DaosGdsBackend
  daosgds.pool: <pool>
  daosgds.container: <cont>      # replicated oclass, chunk 4194304
  daosgds.gpu_buffer_gb: 6       # GPU 스테이징 풀 — inflight × KV 크기 이상
  daosgds.io_workers: 16
enable_async_loading: False      # True 면 lookup 시점 prefetch 로 요청 간 겹침
```

`kv_connector` 는 in-process 와 같은 `LMCacheConnectorV1` 을 쓴다. 런처 예시는
[`deploy/launchers/run_vllm_gds_c5.sh`](deploy/launchers/run_vllm_gds_c5.sh).

**빌드 검증**은 세 단계로 좁혀 들어간다 — 위에서 실패하면 아래는 볼 필요가 없다:

```bash
gcc -O2 -o dmabuf_mr    tests/dmabuf_mr.c    -libverbs -lcuda        # 플랫폼 능력만 (DAOS 배제)
gcc -O2 -o ucp_cuda_reg tests/ucp_cuda_reg.c -include string.h \
    -I$U/include -L$U/lib64 -lucp -lucs -luct -lcuda -Wl,-rpath,$U/lib64   # UCX 만
gcc -O2 -o dfs_gpu_rt   tests/dfs_gpu_rt.c   -I$P/include -L$P/lib64 \
    -ldaos -ldfs -lgurt -lcart -luuid -lcuda -pthread -Wl,-rpath,$P/lib64  # 전체 경로 왕복
```

패치별 증상·원인, 정합성 이슈, 측정 결과는 [`gpudirect/README.md`](gpudirect/README.md) 에
있다.

### completion-ordered 스트리밍

`lmcache_daos/streaming.py`. `read ⊕ H2D` 직렬 합성을 겹쳐 1.55x(33.7 GB/s). 추가 빌드는
없지만 **실제 서빙 반영은 LMCache 상류에 streaming API 가 열려야 한다.** MP 모드에서는
서버가 L2 load 완료를 태스크 단위로 받으므로 구조적으로 겹침이 가능하다.

## 테스트

DAOS 없이 (serde 프레이밍 로직):

```bash
python3 tests/test_serde.py
```

DAOS 가 있는 박스에서:

```bash
daos cont create <pool> <cont> --type POSIX
export DAOS_TEST_POOL=<pool> DAOS_TEST_CONT=<cont>

python3 tests/test_dfs_roundtrip.py        # T1  DFS 왕복 (LMCache 불필요)
python3 tests/test_connector_roundtrip.py  # T2  커넥터 왕복
python3 tests/test_plugin_routing.py       # T3  플러그인 라우팅 + daos:// 거부
python3 tests/test_partial_object.py       # T4  잘린 객체 → 오탐 hit 없음
python3 tests/test_concurrent_writers.py   # T5  동일 키 동시 writer
python3 tests/test_first_store_race.py     # T5b 첫 저장과 경합하는 읽기 (0 본문 오탐 hit 없음)
python3 tests/test_list_and_remove.py      # T7  list() + remove_sync()
python3 tests/test_batched.py              # T8  batched_get / batched_put
python3 tests/test_manyread.py             #     무결성 재현기 (28 MB × 30)
```

T2~T5 는 멱등하다 — 시작 시 대상 키를 제거하므로 반복 실행할 수 있다.

GPU + vLLM 이 있는 박스에서 (E2E):

```bash
POOL=<pool> CONT=<cont> bash tests/phase3_vllm_e2e.sh       # miss → store → 재시작 → hit
POOL=<pool> CONT=<cont> bash tests/phase3_multi_replica.sh  # replica 2개가 공유 L2 재사용
```

마이크로벤치와 클라이언트측 측정 하네스는 각각 `tests/bench_*.py` 와
[`bench/README.md`](bench/README.md) 에 있다.

## 저장소 구조

```
lmcache_daos/     커넥터 본체 (connector / dfs_binding / serde / streaming / gds_backend)
                    mp/  LMCache MP 모드용 L2 어댑터 + vLLM 커넥터
shim/             daos_evshim.c — sizeof(daos_event_t) 를 C 쪽에 두는 선택적 shim
examples/         LMCache 설정 예시
tests/            게이트 테스트 + 마이크로벤치 (DAOS 필요)
bench/            클라이언트측 측정 하네스 (vLLM+LMCache E2E)
deploy/           환경 재구성 — 런처·Containerfile·설정·호스트 스냅샷
gpudirect/        dfs_*_gpu() 스택 — DAOS/UCX/Mercury 패치와 3단 검증 도구
doc/              설계·검증 기록, 그림, 상류 제출 초안
```

## 문서

| 문서 | 내용 |
|---|---|
| [`doc/DESIGN-AND-VALIDATION.md`](doc/DESIGN-AND-VALIDATION.md) | **전체 기록** — 설계 근거, 실측 검증 결과, 운영 주의사항, 미해결 지점 |
| [`deploy/README.md`](deploy/README.md) | 환경 재구성 가이드 + 측정 전 체크리스트 (모르면 결과가 조용히 무효가 된다) |
| [`gpudirect/README.md`](gpudirect/README.md) | GPU-direct 스택의 패치와 검증 절차 |
| [`doc/RANK-GUARD.md`](doc/RANK-GUARD.md) | rank 가드 — 저장 노드 재부팅 중 캐시가 멈추지 않게 하는 설정·풀 선택·상한 기준·실측 |
| [`doc/MP-MODE-PLAN.md`](doc/MP-MODE-PLAN.md) | MP 모드 L2 어댑터 설계·결과 |
| [`doc/MP-VS-HUB-BENCHMARK.md`](doc/MP-VS-HUB-BENCHMARK.md) | MP 모드 vs 기존 벤치마크 재측정 |
| [`doc/lmcache-mp-l2-assessment.md`](doc/lmcache-mp-l2-assessment.md) | LMCache MP 모드 L2 어댑터 평가 |
| [`doc/upstream/`](doc/upstream/) | 상류(libfabric / LMCache / DAOS)에 제출할 초안 |
| [`bench/README.md`](bench/README.md) | 측정 하네스 색인과 판정 기준 |

## 현황과 한계

기능·정합성 게이트(T0–T8, Phase 3)는 전부 PASS 이고 cross-node 공유까지 검증됐다.
남은 것:

- **용량 정책이 없다.** `list()`/`remove_sync()` 로 수단은 갖췄지만 무엇을 언제 지울지는
  미정이다. 그대로 두면 컨테이너가 단조 증가한다.
- **`list()` 가 돌려주는 이름은 `CacheEngineKey` 로 되돌릴 수 없다.** `_key_to_path` 가
  sha256 해싱이라 64자 다이제스트가 나온다. 용량 작업에는 충분하지만 이름에서 키를
  복원하는 소비자에는 못 쓴다.
- **`put()` 이 드물게 `EINVAL`.** 여러 핸들이 같은 부모 디렉터리에 동시 create 할 때
  발생한다(10회 × 16스레드에서 1/160). 재시도는 아직 없다.
- **retrieve 상한은 `read ⊕ H2D` 직렬 합성**이다. 스트리밍으로 1.55x 를 확보했지만
  서빙 반영은 LMCache 상류 API 대기 중이다.
- 다중 클라이언트 메타데이터 경합, rank 증설 시 선형 확장성은 미측정.

전체 목록과 각 항목의 근거는
[`doc/DESIGN-AND-VALIDATION.md`](doc/DESIGN-AND-VALIDATION.md) 의 "알려진 미해결 지점"
절에 있다.

## 기여

이 저장소는 사내 GitLab(`exastor/lmcache-daos`)이 상류이고, `main` 은 GitHub
[`gluesys/lmcache-daos`](https://github.com/gluesys/lmcache-daos) 로 push mirror 된다.
**GitHub 쪽에 직접 푸시하지 말 것** — 미러가 덮어쓴다.

문서에 나오는 IP 주소는 모두 문서용 대역(RFC 5737 / RFC 2544)으로 치환돼 있다. 호스트
suffix 는 원본과 같아 문서 안의 상호 참조는 그대로 유효하다.

## 기여

이 저장소의 상류는 사내 GitLab 이고 GitHub 는 **push mirror** 다. GitHub 에 직접 푸시하면
다음 미러 실행 때 덮어써진다. 이슈·PR 을 여는 방법과 우리가 그걸 어떻게 받아 가는지는
[`CONTRIBUTING.md`](CONTRIBUTING.md) 에 있다. 취약점 신고는 이슈가 아니라
[`SECURITY.md`](SECURITY.md) 의 경로로. 행동 강령은 [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md),
변경 이력은 [`CHANGELOG.md`](CHANGELOG.md).

## 라이선스

Apache License 2.0 — `LICENSE` 참조. 저작권 Gluesys Co., Ltd.

LMCache(Apache-2.0)의 확장점에 붙는 플러그인이고, DAOS 클라이언트
라이브러리는 ctypes 로 런타임에 링크할 뿐 재배포하지 않는다. `gpudirect/patches/`
의 패치들은 상류 프로젝트(DAOS·UCX·Mercury·libfabric)에 대한 diff 이므로 인용된
문맥 줄은 각 상류 라이선스를 따른다 — 자세한 내용은 `NOTICE`.
