"""메인 윈도우 — 얇은 뷰: 위젯 조립 + 이벤트 표시만.

원칙 (PLANNING.md):
  - 모델/샘플러/스케줄러/해상도/UC 프리셋 콤보는 전부 ModelSpec에서 채운다.
  - 생성 시작 시 위젯 상태를 불변 GenerationJob으로 1회 스냅숏 — 이후 워커는
    위젯을 만지지 않는다.
  - 서비스 이벤트는 QtEventBridge 시그널로만 수신한다.
"""

from __future__ import annotations

import dataclasses
import logging
import random
import threading
from collections.abc import Callable
from pathlib import Path

import platformdirs
import shiboken6
from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QTimer, QUrl, Signal, SignalInstance
from PySide6.QtGui import QAction, QColor, QDesktopServices, QKeySequence, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..core import gallery_search, scene_queue, settings_file
from ..core.api.client import NAIClient
from ..core.api.model_specs import MODEL_REGISTRY, ModelSpec, get_spec
from ..core.api.models import CharacterCaption, GenerationRequest
from ..core.api.subscription import OpusUsage
from ..core.arena.finale import finale_total
from ..core.arena.store import DATA_FILENAME as ARENA_DATA_FILENAME
from ..core.arena.store import ArenaStore
from ..core.backup import (
    SECTION_APP_DATA,
    SECTION_ARENA,
    SECTION_ARTIST_COMBOS,
    BackupError,
    BackupLocations,
    create_backup,
    merge_restored_settings,
    read_manifest,
    restore_backup,
    suggested_name,
)
from ..core.credit_estimator import CreditEstimator, format_estimate, with_extra_anlas
from ..core.enhance import apply_enhance, build_enhance_provider, unusable_sources
from ..core.i18n.manager import I18nManager
from ..core.llm.prompt_config import DEFAULT_CONFIG_FILENAME as LLM_PROMPTS_FILENAME
from ..core.logging_setup import configure_logging, crash_log_path, log_path
from ..core.metadata.reuse import ReusableSettings
from ..core.presets import CharacterPromptPreset, GenerationPreset, PresetError, PresetStore
from ..core.prompt_dynamics import expand_preview, has_dynamic_syntax
from ..core.prompt_lock import apply_locked, apply_locked_characters
from ..core.resolution_catalog import ResolutionCatalog, parse_group
from ..core.result_history import HistoryEntry, ResultHistory
from ..core.result_summary import ResultLabels, compose_result_summary
from ..core.scene_queue import (
    Scene,
    SceneQueueController,
    SceneSet,
    plan_steps,
    total_images,
)
from ..core.settings import accounts, credentials
from ..core.settings.schema import (
    APP_NAME,
    QUICK_COUNT_SLOTS,
    SECTION_AI_SETTINGS,
    SECTION_CHARACTERS,
    SECTION_ENHANCE,
    SECTION_GENERATE,
    SECTION_IMAGE_SOURCE,
    SECTION_MODEL,
    SECTION_PRECISE_REFERENCE,
    SECTION_PROMPT,
    SECTION_RESOLUTION,
    AppSettings,
    CharacterPromptState,
    duplicate_action,
)
from ..core.settings.store import ensure_dirs, save_settings, system_settings_path
from ..core.settings_batch import SettingsBatchController
from ..core.tag_completer import TagCompleter, resolve_database_path
from ..core.tag_knowledge import BLOCKED_PAUSE, TagKnowledgeService
from ..core.tag_knowledge_store import open_store
from ..core.updates import RELEASES_PAGE, ReleaseInfo, check_for_update
from ..core.wildcards.catalog import WildcardCatalog
from ..core.wildcards.line_source import WildcardLineSource
from ..services.arena_service import ArenaService, build_finale_provider
from ..services.events import (
    GenerationEvent,
    ImageCompleted,
    ImageRetrying,
    ImageStarted,
    JobFinished,
    JobStarted,
    WaitingNext,
)
from ..services.generation_service import GenerationJob, GenerationService
from .accounts_dialog import AccountsDialog
from .arena import ArenaDialog
from .artist_combo_dialog import ArtistComboDialog
from .backup_dialog import BackupDialog
from .gallery_view import GalleryView
from .image_info_dialog import ImageInfoDialog
from .log_dialog import LogDialog
from .login_dialog import LoginDialog
from .options_dialog import OptionsDialog
from .options_pages import open_in_file_manager
from .preset_manager_dialog import PresetManagerDialog
from .qt_bridge import QtEventBridge
from .scene_queue_dialog import SceneQueueDialog
from .tag_completer_dropdown import TagCompleterDropdown, TagKnowledgeSource
from .widgets.character_prompts import CharacterPromptsWidget, CharacterSlot
from .widgets.collapsible_section import CollapsibleSection, compose_ai_summary
from .widgets.enhance_panel import SUPPORTED_SUFFIXES, EnhancePanel
from .widgets.flow_layout import FlowLayout
from .widgets.history_strip import HistoryStrip
from .widgets.image_source import ImageSourceWidget
from .widgets.precise_reference import ANLAS_PER_REFERENCE, PreciseReferencePanel
from .widgets.prompt_overlay import PromptOverlay
from .widgets.prompt_tabs import PromptTabs
from .widgets.resize_handle import ResizeHandle
from .widgets.resolution_panel import ResolutionPanel
from .widgets.section_board import EDGE_BOTTOM, EdgeDock, SectionList
from .widgets.status_bar_gauge import StatusBarGauge
from .widgets.wheel_guard import guard_wheel
from .widgets.zoomable_image_view import ZoomableImageView

logger = logging.getLogger(__name__)

_ERROR_TYPE_TO_KEY = {
    "AuthError": "errors.auth_error",
    "InsufficientAnlasError": "errors.payment_required",
    "NetworkError": "errors.network_error",
    "RateLimitError": "errors.api_error",
    "PayloadRejectedError": "errors.api_error",
    "ServerBlockedError": "errors.server_blocked",
    "ServerBusyError": "errors.network_error",
    "FixedSeedBatchError": "errors.fixed_seed_batch",
}


WINDOW_SIZE = (1180, 760)
SPLITTER_SIZES = (460, 720)  # 입력 패널 / 결과 패널
#: 좌측 입력 패널을 여기까지 좁힐 수 있다 — 기본 폭(460)의 절반. 이 아래로는
#: 프롬프트 입력창이 한 줄도 제대로 안 보여 의미가 없다. 줄바꿈은 FlowLayout이 맡는다.
LEFT_PANEL_MIN_WIDTH = 230
#: 캐릭터 프롬프트 섹션의 최소 높이(핸들로 조절)를 저장하는 QSettings 키.
CHARACTER_HEIGHT_KEY = "ui/character_prompts_height"


def _format_seconds(value: float) -> str:
    """3.0 → "3", 2.5 → "2.5" (상태바에 소수점이 지저분하게 남지 않도록)."""
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _format_duration(seconds: int) -> str:
    """7888 → "2h 11m" (크레딧 충전까지 남은 시간)."""
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else f"{seconds}s"


def _has_dynamic_prompt(request: GenerationRequest) -> bool:
    """요청의 프롬프트에 생성마다 다르게 전개되는 문법이 있는가 (와일드카드·랜덤 선택 등)."""
    texts = [request.prompt, request.negative_prompt]
    for caption in request.characters:
        texts += [caption.prompt, caption.uc]
    return any(has_dynamic_syntax(text) for text in texts)


class MainWindow(QMainWindow):
    _anlas_fetched = Signal(object)  # dict | Exception — 워커 스레드에서 emit
    _update_checked = Signal(object, bool)  # ReleaseInfo | None, 사용자가 직접 눌렀는가

    def __init__(
        self,
        i18n: I18nManager,
        settings: AppSettings,
        client: NAIClient,
        service: GenerationService,
        bridge: QtEventBridge,
    ) -> None:
        super().__init__()
        self._i18n = i18n
        self._settings = settings
        self._client = client
        self._service = service

        bridge.event_received.connect(self._on_generation_event)
        self._anlas_fetched.connect(self._on_anlas_fetched)
        self._update_checked.connect(self._on_update_checked)
        i18n.subscribe(self._on_language_changed)

        # M3: Credit Estimator — compute remaining images from credit observations
        data_dir = Path(platformdirs.user_data_dir(APP_NAME))
        self._credit_estimator = CreditEstimator(data_dir)
        self._credit_estimator.load()

        # M3: Tag Completer — 실제 로드와 드롭다운 부착은 _refresh_tag_completer()가 한다
        self._tag_completer = TagCompleter()
        # 태그 지식 지표 — 캐시를 모든 입력란이 같이 쓰도록 하나만 둔다. 서버 응답은 디스크에도
        # 남겨(90일) 다시 켜도 같은 입력은 묻지 않는다. 파일을 못 열면 메모리 캐시만 쓴다.
        self._tag_knowledge = TagKnowledgeService(store=open_store())

        # M3: Preset Store — named parameter snapshots (경로는 옵션에서 바꿀 수 있다, Req 2.5)
        self._preset_store = PresetStore(Path(settings.presets_dir))

        #: 로그인 상태. 생성 버튼 활성 조건에 `_is_running`과 함께 들어간다.
        #: 실제 값은 창을 띄운 쪽이 `set_logged_in()`으로 정해 준다.
        self._logged_in = client.session.is_logged_in

        self._qsettings = QSettings()
        #: 세팅별 연속 생성의 상태·진행 판정 (Qt-free). 파일 선택·잡 시작·상태바는
        #: 아래 뷰 메서드가 맡고, "다음 파일 자리"와 "계속할지"만 이 컨트롤러가 정한다.
        self._settings_batch = SettingsBatchController()
        #: 실행 중인 잡의 요청 / 마지막으로 이미지가 나온 요청. 동일 조건 재생성 감지가 쓴다.
        #: 완성된 것만 기억한다 — 실패한 생성을 같은 값으로 다시 시도하는 길을 막으면 안 된다.
        self._running_request: GenerationRequest | None = None
        self._last_completed_request: GenerationRequest | None = None
        #: 결과 오버레이가 보여 줄 요청 — 와일드카드가 전개된, 그 장에 실제로 보낸 값이다.
        #: `_last_completed_request`(동일 조건 재생성 감지용)와 달리 전개 후 값이라 다르다.
        self._overlay_request: GenerationRequest | None = None
        #: F9로 입력 패널을 접기 직전의 스플리터 폭 — 다시 누르면 여기로 되돌린다.
        self._wide_splitter_sizes: list[int] | None = None
        #: 그림체 아레나 — 창을 처음 열 때 만든다. 쓰지 않는 사용자가 시작할 때마다
        #: `arena.json`을 읽을 이유가 없고, 만들어지기 전에는 가로챌 이벤트도 없다.
        self._arena: ArenaService | None = None
        self._arena_dialog: ArenaDialog | None = None
        #: 결과 패널 히스토리 — 이번 실행에서 만든 최근 결과와 지금 보고 있는 장.
        self._result_history = ResultHistory()
        #: 씬 큐의 진행 판정 (Qt-free)과, 실행을 시작할 때 굳혀 둔 씬 목록. 실행 중에
        #: 창에서 씬을 고쳐도 돌고 있는 큐는 흔들리지 않는다.
        self._scene_queue = SceneQueueController()
        self._scene_run: list[Scene] = []
        self._scene_run_set = SceneSet()
        self._scene_name = ""
        self._scene_queue_dialog: SceneQueueDialog | None = None
        self._artist_combo_dialog: ArtistComboDialog | None = None
        #: 백업에서 가져온 설정. 있으면 종료할 때 화면 값 대신 이것을 저장한다
        #: (`settings_to_save`) — 다음 실행부터 적용된다.
        self._restored_settings: AppSettings | None = None

        self._build_ui()
        # 이미지를 창 어디에 놓든 이미지 정보를 읽는다 (V4 동작). 기본 위젯(입력칸·콤보 등)은
        # 파일 URL을 경로 문자열로 붙여 버려서, 프롬프트·캐릭터 슬롯 같은 "정해진 자리"를
        # 벗어난 드롭이 텍스트가 되곤 했다. 앱 전역 필터로 이미지 드롭을 가로채 해결한다.
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        self._resize_handle.restore_height()
        self._character_handle.restore_height()
        self._restore_splitters()
        self._setup_m3_components()
        self._populate_models()
        self._apply_settings()
        self.retranslate()
        # 창 스스로 로그인 상태와 버튼을 맞춰 둔다. 호출한 쪽이 set_logged_in()을
        # 부르지 않아도 어긋나지 않게 (로그아웃 상태로 뜰 수 있다).
        self._refresh_generate_buttons()
        self.refresh_anlas()
        if settings.check_updates_on_start:
            self.check_for_updates(manual=False)

    # ── UI 조립 ───────────────────────────────────────────

    def _build_ui(self) -> None:
        splitter = self._splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.setCentralWidget(splitter)
        if not self._restore_window_geometry():
            self.resize(*WINDOW_SIZE)
        self.setAcceptDrops(True)  # PNG를 끌어다 놓으면 생성 정보 표시

        # 왼쪽: 입력 — 섹션마다 SectionFrame으로 감싸 순서를 바꿀 수 있게 한다.
        # 추가하는 순서가 기본 순서다 (레이아웃 초기화가 이 순서로 되돌린다).
        # 그룹 박스·접이식 섹션은 제목이 이미 보이므로 그립 줄에는 제목을 띄우지 않는다
        # (show_title=False). 제목이 없는 모델 행만 그립 옆에 이름을 단다.
        left = self.section_list = SectionList(self._i18n)

        # 프롬프트 / Undesired Content — 탭 전환 (웹 UI·V4.5와 동일, 세로 공간 절약)
        self.prompt_group = QGroupBox()
        pg_layout = QVBoxLayout(self.prompt_group)
        self.prompt_tabs = PromptTabs(self._i18n)
        self.prompt_tabs.setMinimumHeight(150)
        pg_layout.addWidget(self.prompt_tabs)
        self._resize_handle = ResizeHandle(self.prompt_tabs, self._qsettings)
        pg_layout.addWidget(self._resize_handle)
        self.prompt_edit = self.prompt_tabs.prompt_edit
        self.negative_edit = self.prompt_tabs.negative_edit

        left.add_section(SECTION_PROMPT, "ui.prompt_group", self.prompt_group, show_title=False)

        # 캐릭터 프롬프트 — 기본은 프롬프트 바로 아래 (V5도 지원, 캡처의 characterPrompts).
        # 프롬프트와 따로 옮길 수 있으므로 둘 사이 스플리터 대신 높이 핸들을 따로 둔다.
        # 슬롯이 늘면 그만큼 자라야 하므로 높이를 고정하지 않고 최소 높이만 정한다.
        self.character_prompts = CharacterPromptsWidget(self._i18n)
        characters_body = QWidget()
        characters_layout = QVBoxLayout(characters_body)
        characters_layout.setContentsMargins(0, 0, 0, 0)
        characters_layout.setSpacing(0)
        characters_layout.addWidget(self.character_prompts)
        self._character_handle = ResizeHandle(
            self.character_prompts,
            self._qsettings,
            settings_key=CHARACTER_HEIGHT_KEY,
            default_height=ResizeHandle.MIN_HEIGHT,
            minimum_only=True,
        )
        characters_layout.addWidget(self._character_handle)
        left.add_section(SECTION_CHARACTERS, "ui.character_prompts", characters_body, show_title=False)

        # 모델 — 접힘 영역 밖 (모델을 바꾸면 샘플러·해상도 카탈로그가 전부 바뀐다)
        self.model_row = QWidget()
        model_layout = QHBoxLayout(self.model_row)
        model_layout.setContentsMargins(0, 0, 0, 0)
        self.model_label = QLabel()
        self.model_combo = QComboBox()
        model_layout.addWidget(self.model_label)
        model_layout.addWidget(self.model_combo, stretch=1)
        left.add_section(SECTION_MODEL, "ui.model", self.model_row)

        # 해상도 — 접힘 상태와 무관하게 항상 편집 가능 (Req 10.1, 10.2)
        self.resolution_panel = ResolutionPanel(self._i18n)
        left.add_section(SECTION_RESOLUTION, "resolution.title", self.resolution_panel, show_title=False)

        # AI 설정 — 자주 바꾸지 않는 값은 접어 둔다 (Req 11.1)
        self.ai_settings_body = QWidget()
        form = QFormLayout(self.ai_settings_body)
        form.setContentsMargins(0, 0, 0, 0)
        # 패널이 좁아지면 "라벨 | 값" 두 칸을 유지하지 못한다 — 그럴 때만 라벨을 값 위로 내린다.
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.sampler_combo = QComboBox()
        self.scheduler_combo = QComboBox()
        self.steps_spin = QSpinBox()
        self.steps_spin.setRange(1, 150)
        self.cfg_spin = QDoubleSpinBox()
        self.cfg_spin.setRange(0.0, 30.0)
        self.cfg_spin.setSingleStep(0.1)
        # Prompt Guidance Rescale — 범위는 core/validation.py의 ParamSpec과 맞춘다
        self.rescale_spin = QDoubleSpinBox()
        self.rescale_spin.setRange(0.0, 1.0)
        self.rescale_spin.setSingleStep(0.05)
        self.rescale_spin.setDecimals(2)
        self.uc_preset_combo = QComboBox()
        self.quality_check = QCheckBox()
        self.quality_check.setChecked(True)

        seed_row = QHBoxLayout()
        self.seed_edit = QLineEdit()
        self.seed_edit.setPlaceholderText("0")
        self.seed_random_check = QCheckBox()
        self.seed_random_check.setChecked(True)
        self.seed_random_check.toggled.connect(lambda on: self.seed_edit.setEnabled(not on))
        self.seed_edit.setEnabled(False)
        seed_row.addWidget(self.seed_edit)
        seed_row.addWidget(self.seed_random_check)

        self.sampler_label = QLabel()
        self.scheduler_label = QLabel()
        self.steps_label = QLabel()
        self.cfg_label = QLabel()
        self.rescale_label = QLabel()
        self.seed_label = QLabel()
        self.uc_preset_label = QLabel()
        form.addRow(self.sampler_label, self.sampler_combo)
        form.addRow(self.scheduler_label, self.scheduler_combo)
        form.addRow(self.steps_label, self.steps_spin)
        form.addRow(self.cfg_label, self.cfg_spin)
        form.addRow(self.rescale_label, self.rescale_spin)
        form.addRow(self.seed_label, seed_row)
        form.addRow(self.uc_preset_label, self.uc_preset_combo)
        form.addRow(self.quality_check)

        self.ai_section = CollapsibleSection(
            self._i18n, "image_options.title", summary_provider=self._compose_ai_summary
        )
        self.ai_section.set_content(self.ai_settings_body)
        left.add_section(SECTION_AI_SETTINGS, "image_options.title", self.ai_section, show_title=False)

        # i2i / 인페인팅 입력 (이미지 없으면 t2i)
        self.image_source = ImageSourceWidget(self._i18n)
        self.image_source.changed.connect(self._on_image_source_changed)
        self.image_source.setVisible(False)  # 보기 메뉴(F2)로 켠다
        left.add_section(SECTION_IMAGE_SOURCE, "image_source.title", self.image_source, show_title=False)

        # Enhance(강화 업스케일) — i2i와 같은 img2img 경로를 쓰지만 크기·프롬프트를
        # 배율에서 계산한다 (core/enhance.py). 둘 다 켜면 어느 쪽이 요청을 만드는지
        # 알 수 없으므로 보기 메뉴에서 서로 배타로 묶는다.
        self.enhance_panel = EnhancePanel(self._i18n)
        self.enhance_panel.changed.connect(self._on_enhance_changed)
        self.enhance_panel.source_loaded.connect(self._on_enhance_source_loaded)
        self.enhance_panel.folder_requested.connect(self._on_enhance_folder)
        self.enhance_panel.setVisible(False)  # 보기 메뉴(F4)로 켠다
        left.add_section(SECTION_ENHANCE, "enhance.title", self.enhance_panel, show_title=False)

        # Precise Reference (V5) — 레퍼런스 장당 Anlas가 들어 기본은 숨긴다 (보기 메뉴 F12).
        # t2i·i2i 어느 쪽과도 같이 쓸 수 있으므로 i2i·강화와 배타로 묶지 않는다.
        self.precise_reference = PreciseReferencePanel(self._i18n)
        self.precise_reference.setVisible(False)
        left.add_section(
            SECTION_PRECISE_REFERENCE, "precise_reference.title", self.precise_reference, show_title=False
        )

        self._wire_sections()

        # 스크롤하다 커서가 지나가는 것만으로 값이 바뀌지 않게 한다
        self._wheel_guard = guard_wheel(left)
        self.character_prompts.share_wheel_guard(self._wheel_guard)
        self.precise_reference.share_wheel_guard(self._wheel_guard)

        # 좌측 패널이 길어 세로 공간을 넘기므로 스크롤 영역으로 감싼다
        left_scroll = QScrollArea()
        left_scroll.setWidget(left)
        left_scroll.setWidgetResizable(True)
        left_scroll.setMinimumWidth(LEFT_PANEL_MIN_WIDTH)

        # 생성 바는 스크롤 밖에 고정한다 (기본은 웹 UI처럼 상태바 바로 위).
        # 입력을 아무리 스크롤해도 생성 버튼은 늘 같은 자리에 있다. 잠금을 풀면
        # 스크롤 영역 위/아래 중 한 곳으로만 옮길 수 있다.
        self.generate_dock = EdgeDock(
            self._i18n,
            left_scroll,
            SECTION_GENERATE,
            "generate.title",
            self._build_generate_bar(),
            show_title=False,
        )
        splitter.addWidget(self.generate_dock)

        left.order_changed.connect(self._on_section_order_changed)
        self.generate_dock.edge_changed.connect(self._on_generate_edge_changed)

        # 오른쪽: 결과 미리보기 — 마우스 스크롤로 확대/축소된다 (ZoomableImageView)
        self.preview_label = ZoomableImageView()
        # 방금 만든 이미지의 프롬프트를 이미지 위에 겹쳐 보여 준다 (보기 메뉴에서 켠다).
        # 레이아웃이 아니라 절대 위치라, 켜고 꺼도 이미지 크기는 그대로다.
        self.result_overlay = PromptOverlay(self.preview_label)
        # 이미지 아래 — 이번 실행의 최근 결과 썸네일 줄. 결과가 생기기 전에는 숨어 있다.
        self.history_strip = HistoryStrip()
        self.history_strip.setVisible(False)
        self.history_strip.entry_selected.connect(self._on_history_selected)
        self.history_strip.entry_activated.connect(self._on_history_activated)
        self.result_panel = QWidget()
        result_layout = QVBoxLayout(self.result_panel)
        result_layout.setContentsMargins(0, 0, 0, 0)
        result_layout.setSpacing(0)
        result_layout.addWidget(self.preview_label, 1)
        result_layout.addWidget(self.history_strip)
        splitter.addWidget(self.result_panel)
        splitter.setSizes(list(SPLITTER_SIZES))

        # 상태바 — V5 생성 크레딧 게이지 + Anlas 잔액
        self.status_label = QLabel()
        self.usage_label = QLabel()
        self.usage_bar = QProgressBar()
        self.usage_bar.setRange(0, 100)
        self.usage_bar.setTextVisible(False)
        self.usage_bar.setFixedSize(110, 12)
        self.anlas_label = QLabel()
        self.login_label = QLabel()  # 로그인 상태 (V4의 label_loginstate 대응)

        # M3: CreditEstimator gauge — "X% (~N images)" display
        self._credit_gauge = StatusBarGauge(self._credit_estimator)
        self._credit_gauge.setVisible(False)

        self.statusBar().addWidget(self.status_label, stretch=1)
        self.statusBar().addPermanentWidget(self._credit_gauge)
        self.statusBar().addPermanentWidget(self.usage_label)
        self.statusBar().addPermanentWidget(self.usage_bar)
        self.statusBar().addPermanentWidget(self.anlas_label)
        self.statusBar().addPermanentWidget(self.login_label)
        self._show_usage(None)

        # 메뉴: 파일 / 보기 / 언어
        self.file_menu = self.menuBar().addMenu("")
        self.login_action = self.file_menu.addAction("")
        self.login_action.setShortcut("Ctrl+I")  # V4와 같은 단축키
        self.login_action.triggered.connect(self._on_open_login)
        # 계정을 여러 개 쓰는 사용자를 위한 토큰 전환 창 (최대 4개)
        self.accounts_action = self.file_menu.addAction("")
        self.accounts_action.setShortcut("Ctrl+Shift+I")
        self.accounts_action.triggered.connect(self._on_open_accounts)
        # 설정 파일 저장/불러오기 (V4의 Ctrl+S). V4는 불러오기가 Ctrl+L이었지만
        # V5에서 Ctrl+L은 로그 보기라 Ctrl+O를 쓴다.
        self.file_menu.addSeparator()
        self.save_settings_action = self.file_menu.addAction("")
        self.save_settings_action.setShortcut("Ctrl+S")
        self.save_settings_action.triggered.connect(self._on_save_settings_file)
        self.load_settings_action = self.file_menu.addAction("")
        self.load_settings_action.setShortcut("Ctrl+O")
        self.load_settings_action.triggered.connect(self._on_load_settings_file)

        # 전체 백업 — 설정·프리셋·와일드카드 등을 zip 하나로 (PC 이전용)
        self.file_menu.addSeparator()
        self.backup_export_action = self.file_menu.addAction("")
        self.backup_export_action.triggered.connect(self._on_backup_export)
        self.backup_import_action = self.file_menu.addAction("")
        self.backup_import_action.triggered.connect(self._on_backup_import)

        # 설정 진입점은 여기 하나뿐이다 (Req 1.1)
        self.file_menu.addSeparator()
        self.options_action = self.file_menu.addAction("")
        self.options_action.setShortcut("Ctrl+,")
        self.options_action.triggered.connect(self.open_options)

        # 보기 (V4.5 참조) — 결과 패널 토글 / 레이아웃 초기화 / i2i 표시
        self.view_menu = self.menuBar().addMenu("")
        self.result_panel_action = self.view_menu.addAction("")
        self.result_panel_action.setCheckable(True)
        self.result_panel_action.setChecked(True)
        self.result_panel_action.setShortcut("F11")
        self.result_panel_action.toggled.connect(self._on_toggle_result_panel)

        # 입력 패널을 최소 폭까지 접었다 펴는 프리셋. 스플리터를 매번 끌지 않아도 되게.
        self.narrow_panel_action = self.view_menu.addAction("")
        self.narrow_panel_action.setCheckable(True)
        self.narrow_panel_action.setShortcut("F9")
        self.narrow_panel_action.toggled.connect(self._on_narrow_panel_toggled)

        self.reset_layout_action = self.view_menu.addAction("")
        self.reset_layout_action.setShortcut("Ctrl+R")
        self.reset_layout_action.triggered.connect(self.reset_layout)

        # 섹션 순서 잠금 — 잠긴 동안은 그립이 보이지 않아 실수로 끌어 옮길 일이 없다.
        self.lock_sections_action = self.view_menu.addAction("")
        self.lock_sections_action.setCheckable(True)
        self.lock_sections_action.setChecked(True)
        self.lock_sections_action.toggled.connect(self._on_lock_sections_toggled)

        self.view_menu.addSeparator()
        # i2i는 자동 생성에서 잘 쓰지 않으므로 여기서 켤 때만 나타난다
        self.image_source_action = self.view_menu.addAction("")
        self.image_source_action.setCheckable(True)
        self.image_source_action.setShortcut("F2")
        self.image_source_action.toggled.connect(self.image_source.set_active)
        self.image_source_action.toggled.connect(self._on_image_source_toggled)

        self.enhance_action = self.view_menu.addAction("")
        self.enhance_action.setCheckable(True)
        self.enhance_action.setShortcut("F4")
        self.enhance_action.toggled.connect(self.enhance_panel.set_active)
        self.enhance_action.toggled.connect(self._on_enhance_toggled)

        self.precise_reference_action = self.view_menu.addAction("")
        self.precise_reference_action.setCheckable(True)
        self.precise_reference_action.setShortcut("F12")
        self.precise_reference_action.toggled.connect(self.precise_reference.set_active)

        # 결과 프롬프트 오버레이 (V4의 "프롬프트 결과 표시" 체크박스)
        self.result_overlay_action = self.view_menu.addAction("")
        self.result_overlay_action.setCheckable(True)
        self.result_overlay_action.setShortcut("F8")
        self.result_overlay_action.toggled.connect(self._on_result_overlay_toggled)
        self._wire_result_overlay_toggle()

        # 결과 히스토리 줄 — 켬/끔과 앞뒤 이동
        self.result_history_action = self.view_menu.addAction("")
        self.result_history_action.setCheckable(True)
        self.result_history_action.setChecked(True)
        self.result_history_action.toggled.connect(lambda _on: self._sync_history_strip())
        self.history_prev_action = self.view_menu.addAction("")
        self.history_prev_action.setShortcut("Alt+Left")
        self.history_prev_action.triggered.connect(lambda: self._step_history(-1))
        self.history_next_action = self.view_menu.addAction("")
        self.history_next_action.setShortcut("Alt+Right")
        self.history_next_action.triggered.connect(lambda: self._step_history(1))

        # M3: Gallery View action
        self.view_menu.addSeparator()
        self.gallery_action = self.view_menu.addAction("")
        self.gallery_action.setShortcut("F3")
        self.gallery_action.triggered.connect(self._on_open_gallery)

        # 도구 — 이미지 정보 / 로그 보기 (강제 종료처럼 재현이 어려운 문제를 사후에 확인)
        self.tools_menu = self.menuBar().addMenu("")
        # 이미지에서 설정을 되가져오는 창. 파일 메뉴가 아니라 도구에 둔다.
        self.image_info_action = self.tools_menu.addAction("")
        self.image_info_action.triggered.connect(self._on_open_image_info)

        self.tools_menu.addSeparator()
        self.log_action = self.tools_menu.addAction("")
        self.log_action.setShortcut("Ctrl+L")
        self.log_action.triggered.connect(self.open_logs)

        # V5 크레딧 소모량 측정 — 켜면 매 장 후 잔량을 로그에 남긴다 (요청 1회 추가)
        self.measure_credit_action = self.tools_menu.addAction("")
        self.measure_credit_action.setCheckable(True)

        self.tools_menu.addSeparator()

        # NAI 프롬프트 어시스턴트 — WD 태거 + LM Studio를 한 창으로 통합 (Ctrl+G)
        self.assistant_action = self.tools_menu.addAction("")
        self.assistant_action.setShortcut("Ctrl+G")
        self.assistant_action.triggered.connect(self._on_open_assistant)

        # M3: Presets action
        self.arena_action = self.tools_menu.addAction("")
        # 그림체 아레나를 여는 단축키 (A=Arena). Ctrl+A는 텍스트 전체 선택이 먼저
        # 먹으므로 Shift를 끼운다.
        self.arena_action.setShortcut("Ctrl+Shift+A")
        self.arena_action.triggered.connect(self._on_open_arena)
        self.presets_action = self.tools_menu.addAction("")
        self.presets_action.setShortcut("Ctrl+P")
        self.presets_action.triggered.connect(self._on_open_presets)
        # 씬 큐 (Q=Queue) / 아티스트 조합 편집 (C=Combo)
        self.scene_queue_action = self.tools_menu.addAction("")
        self.scene_queue_action.setShortcut("Ctrl+Shift+Q")
        self.scene_queue_action.triggered.connect(self._on_open_scene_queue)
        self.artist_combos_action = self.tools_menu.addAction("")
        self.artist_combos_action.setShortcut("Ctrl+Shift+C")
        self.artist_combos_action.triggered.connect(self._on_open_artist_combos)

        # 폴더 — 자주 여는 세 곳을 바로 연다 (V4와 같은 단축키: F5/F6/F7)
        self.folders_menu = self.menuBar().addMenu("")
        self.open_results_action = self.folders_menu.addAction("")
        self.open_results_action.setShortcut("F5")
        self.open_results_action.triggered.connect(lambda: self._open_folder("save_dir"))
        self.open_wildcards_action = self.folders_menu.addAction("")
        self.open_wildcards_action.setShortcut("F6")
        self.open_wildcards_action.triggered.connect(lambda: self._open_folder("wildcards_dir"))
        self.open_presets_action = self.folders_menu.addAction("")
        self.open_presets_action.setShortcut("F7")
        self.open_presets_action.triggered.connect(lambda: self._open_folder("presets_dir"))
        # 아레나 폴더는 단축키를 주지 않는다 — F8은 이미 결과 오버레이가 쓴다.
        self.open_arena_action = self.folders_menu.addAction("")
        self.open_arena_action.triggered.connect(lambda: self._open_folder("arena_dir"))

        # 기타 — 새 버전 확인 (릴리스 zip으로 배포하므로 앱이 대신 알려 준다)
        self.etc_menu = self.menuBar().addMenu("")
        self.update_action = self.etc_menu.addAction("")
        self.update_action.triggered.connect(lambda: self.check_for_updates(manual=True))

        self.language_menu = self.menuBar().addMenu("")
        for code, name in self._i18n.get_available_languages().items():
            action = self.language_menu.addAction(name)
            action.triggered.connect(lambda _=False, c=code: self._set_language(c))

        # 생성 단축키 — 메뉴에 넣지 않고 창에 직접 단다 (키는 옵션 → 생성에서 바꾼다).
        # 버튼이 눌릴 수 있을 때만 동작한다: 로그아웃 상태나 생성 중에는 아무 일도 없다.
        self.generate_once_action = QAction(self)
        self.generate_once_action.triggered.connect(lambda: self._click_if_enabled(self.once_button))
        self.generate_auto_action = QAction(self)
        self.generate_auto_action.triggered.connect(lambda: self._click_if_enabled(self.auto_button))
        self.stop_action = QAction(self)
        self.stop_action.triggered.connect(lambda: self._click_if_enabled(self.stop_button))
        for action in (self.generate_once_action, self.generate_auto_action, self.stop_action):
            self.addAction(action)

        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.resolution_panel.changed.connect(self._on_resolution_changed)  # Req 10.14
        # 예상 소모량은 매수·스텝·해상도가 정한다
        self.count_spin.valueChanged.connect(self._refresh_cost_estimate)
        self.steps_spin.valueChanged.connect(self._refresh_cost_estimate)

        # 프롬프트/캐릭터 프롬프트를 고치면 연속 생성 중 다음 이미지부터 반영한다
        self.prompt_edit.textChanged.connect(self._push_live_prompt)
        self.negative_edit.textChanged.connect(self._push_live_prompt)
        self.quality_check.toggled.connect(self._push_live_prompt)
        self.uc_preset_combo.currentIndexChanged.connect(self._push_live_prompt)
        self.character_prompts.prompts_changed.connect(self._push_live_prompt)

    def _build_generate_bar(self) -> QWidget:
        """매수·간격 + 생성 버튼 한 줄. 스크롤 밖에 고정되는 바."""
        self.generate_group = QGroupBox()
        bar_layout = QVBoxLayout(self.generate_group)
        # 세 줄 모두 FlowLayout — 패널을 좁히면 한 줄에 안 들어가는 위젯이 다음 줄로 넘어간다.
        # QHBoxLayout이면 이 줄들의 최소 폭이 그대로 좌측 패널 하한이 되어 절반까지 못 줄인다.
        batch_row = FlowLayout()
        quick_row = FlowLayout(expand=True)
        button_row = FlowLayout(expand=True)
        bar_layout.addLayout(batch_row)
        bar_layout.addLayout(quick_row)
        bar_layout.addLayout(button_row)

        self.count_spin = QSpinBox()
        self.count_spin.setRange(0, 99999)
        self.count_spin.setMaximumWidth(90)
        self.delay_spin = QDoubleSpinBox()
        self.delay_spin.setRange(0.0, 3600.0)
        self.delay_spin.setSingleStep(0.5)
        self.delay_spin.setMaximumWidth(90)
        self.count_label = QLabel()
        self.delay_label = QLabel()
        # 결과 프롬프트 오버레이 — 생성 UI에서 바로 켜고 끈다 (V4도 결과 이미지 옆에 있었다).
        # 보기 메뉴의 같은 항목(F8)과 서로를 따라간다 — 아래 _wire_result_overlay_toggle 참고.
        self.result_overlay_check = QCheckBox()

        self.once_button = QPushButton()
        self.auto_button = QPushButton()
        self.by_settings_button = QPushButton()  # V4의 "세팅별 연속 생성"
        self.stop_button = QPushButton()
        self.stop_button.setEnabled(False)
        self.once_button.clicked.connect(self._on_generate_once)
        self.auto_button.clicked.connect(self._on_generate_auto)
        self.by_settings_button.clicked.connect(self._on_generate_by_settings)
        self.stop_button.clicked.connect(self._on_stop_clicked)

        batch_row.addWidget(self.count_label)
        batch_row.addWidget(self.count_spin)
        batch_row.addWidget(self.delay_label)
        batch_row.addWidget(self.delay_spin)
        batch_row.addWidget(self.result_overlay_check)

        # 퀵 매수 버튼 — 누르면 그 매수로 바로 연속 생성 (V4.5의 Quick Generation)
        self.quick_buttons: list[QPushButton] = []
        for index in range(QUICK_COUNT_SLOTS):
            button = QPushButton()
            button.clicked.connect(lambda _checked=False, i=index: self._on_quick_generate(i))
            quick_row.addWidget(button)
            self.quick_buttons.append(button)

        button_row.addWidget(self.once_button)
        button_row.addWidget(self.auto_button)
        button_row.addWidget(self.by_settings_button)
        button_row.addWidget(self.stop_button)
        # 생성 전 예상 소모량 — 측정해 둔 값이 있을 때만 숫자가 나온다 (core/credit_estimator.py)
        self.cost_label = QLabel()
        self.cost_label.setStyleSheet("color: gray;")
        self.cost_label.setWordWrap(True)
        # 레퍼런스 장수가 바뀌면 예상 소모량(장당 5 Anlas)도 바뀐다. cost_label이 생긴 뒤에 잇는다.
        self.precise_reference.changed.connect(self._refresh_cost_estimate)
        bar_layout.addWidget(self.cost_label)
        # 스크롤 밖이라 휠 사고가 날 일은 없지만, 값 위젯 규칙은 똑같이 적용한다
        guard_wheel(self.generate_group, self._wheel_guard)
        return self.generate_group

    # ── M3 컴포넌트 초기화 ────────────────────────────────

    def _setup_m3_components(self) -> None:
        """M3 도구 패리티 위젯들을 메인 윈도우에 연결한다.

        _build_ui() 이후에 호출되어야 한다 (위젯이 존재해야 연결 가능).
        """
        # TagCompleter dropdown — 프롬프트/네거티브 + 캐릭터 슬롯 전부에 붙인다 (V4.5와 동일)
        # 같은 드롭다운이 와일드카드 이름(`__`/`##`)도 제안하지만, 읽는 곳은 태그 DB가 아니라
        # 와일드카드 폴더다. 폴더는 창을 띄울 때의 설정 그대로다 — 옵션에서 바꾸면 다음
        # 실행부터 (전개 엔진과 같은 규칙, `options.wildcards_restart_note`). 폴더 안 파일
        # 변화는 카탈로그가 알아서 따라간다.
        self._wildcard_catalog = WildcardCatalog(self._settings.wildcards_dir)
        self._completer_dropdowns: dict[QPlainTextEdit, TagCompleterDropdown] = {}
        self.character_prompts.slot_added.connect(self._attach_slot_completers)
        self.character_prompts.slot_removed.connect(self._detach_slot_completers)
        self.character_prompts.slot_added.connect(lambda _slot: self._apply_prompt_font())
        self._refresh_tag_completer()

        # Gallery View — save_dir 기반 썸네일 그리드
        self._gallery_view: GalleryView | None = None

        # 이미지 정보 창 — 모드리스라 하나만 띄워 두고 파일만 갈아 끼운다
        self._image_info_dialog: ImageInfoDialog | None = None

        # 절약 모드처럼 값을 고정하는 모델로 들어가기 전의 사용자 값 {"steps": 28, ...}.
        # 고정이 풀리면(다른 모델로 돌아가면) 이 값으로 되돌린다. 고정 중인 항목만 키가 있다.
        self._before_lock: dict[str, object] = {}

        # 프롬프트 어시스턴트 창 — 역시 모드리스다. 떠 있는 동안에도 프롬프트를 고치고
        # 생성을 돌릴 수 있어야 해서, 열려 있으면 앞으로 가져오기만 한다.
        # (형이 `AssistantDialog`이 아니라 `QDialog`인 이유: 그 클래스는 LLM 모듈까지
        #  끌고 와서 창을 열 때 지연 임포트한다.)
        self._assistant_dialog: QDialog | None = None

        # 프롬프트/캐릭터 슬롯에 이미지를 놓으면 경로를 붙이지 않고 이미지 정보를 연다
        self.prompt_tabs.image_dropped.connect(self.open_image_info)
        self.character_prompts.slot_added.connect(self._connect_slot_image_drop)
        for slot in self.character_prompts.slots:
            self._connect_slot_image_drop(slot)

    def _connect_slot_image_drop(self, slot: CharacterSlot) -> None:
        """캐릭터 슬롯 입력창에 놓은 이미지도 메인 프롬프트와 똑같이 다룬다."""
        slot.tabs.image_dropped.connect(self.open_image_info)

    def _refresh_tag_completer(self) -> None:
        """설정된 경로(비어 있으면 내장 DB)로 태그 DB를 다시 읽고 드롭다운을 붙인다 (Req 7.3).

        옵션 저장 후에도 이 경로를 다시 타야 한다 — 전에 비활성이었다가 활성이 되는 경우
        (또는 그 반대)가 있어서 부착과 해제를 모두 처리해야 한다.
        """
        self._tag_completer = TagCompleter(resolve_database_path(self._settings.tag_database_path))
        self._tag_completer.load()
        # 등록 와일드카드 줄 — 폴더는 이름 카탈로그와 같은 것을 쓴다 (전개 엔진과 같은 폴더).
        self._wildcard_lines = WildcardLineSource(
            self._wildcard_catalog.directory, self._settings.wildcard_tag_sources
        )
        for dropdown in list(self._completer_dropdowns.values()):
            dropdown.detach()
        self._completer_dropdowns = {}
        self._attach_completer(self.prompt_edit)
        self._attach_completer(self.negative_edit)
        for slot in self.character_prompts.slots:
            self._attach_slot_completers(slot)

    def _attach_completer(self, edit: QPlainTextEdit) -> None:
        """켜져 있는 자동완성만 물려 편집기 하나에 드롭다운을 붙인다.

        태그(`태그` 화면의 DB 파일)와 와일드카드(`폴더` 화면의 와일드카드 폴더)는 읽는 곳도
        스위치도 따로다. 한쪽만 켜져 있으면 그쪽 후보만 뜨고, 둘 다 꺼져 있으면 아예 붙이지
        않는다 (태그 DB를 읽지 못한 것과 태그 자동완성을 끈 것은 다른 이야기다 — 전자는
        드롭다운이 붙은 채 태그 후보만 비어 있고, 와일드카드는 그대로 뜬다).
        """
        tags = self._tag_completer if self._settings.tag_autocomplete_enabled else None
        wildcards = self._wildcard_catalog if self._settings.wildcard_autocomplete_enabled else None
        lines = self._wildcard_lines if self._settings.wildcard_tag_autocomplete_enabled else None
        if lines is not None and not lines.names:
            lines = None  # 등록한 와일드카드가 없으면 켜져 있어도 뜰 것이 없다
        if tags is None and wildcards is None and lines is None:
            return
        knowledge = None
        if self._settings.tag_autocomplete_enabled and self._settings.tag_knowledge_enabled:
            knowledge = TagKnowledgeSource(
                self._tag_knowledge,
                model=self._knowledge_model,
                tooltip=lambda count: self._i18n.get_text("ui.tag_knowledge_tooltip", f"{count:,}"),
            )
        self._completer_dropdowns[edit] = TagCompleterDropdown(
            edit, tags, wildcards, lines, settings=self._qsettings, knowledge=knowledge
        )

    def _attach_slot_completers(self, slot: CharacterSlot) -> None:
        """새로 추가된 캐릭터 슬롯의 프롬프트/UC 입력창에도 자동완성을 붙인다."""
        self._attach_completer(slot.prompt_edit)
        self._attach_completer(slot.uc_edit)
        if self.current_spec().fixed_uc_preset is not None:  # 절약 모드에서 새로 생긴 슬롯도 잠근다
            slot.uc_edit.setReadOnly(True)
            slot.uc_edit.setToolTip(self._i18n.get_text("ui.negative_ignored_by_model"))

    def _detach_slot_completers(self, slot: CharacterSlot) -> None:
        """슬롯이 사라지기 전에 드롭다운을 떼어 낸다 (삭제된 편집기 참조 방지)."""
        for edit in (slot.prompt_edit, slot.uc_edit):
            dropdown = self._completer_dropdowns.pop(edit, None)
            if dropdown is not None:
                dropdown.detach()

    @property
    def _prompt_completer(self) -> TagCompleterDropdown | None:
        """메인 프롬프트에 붙은 드롭다운 (없으면 None)."""
        return self._completer_dropdowns.get(self.prompt_edit)

    @property
    def _negative_completer(self) -> TagCompleterDropdown | None:
        """네거티브 입력창에 붙은 드롭다운 (없으면 None)."""
        return self._completer_dropdowns.get(self.negative_edit)

    # ── 폴더 열기 ────────────────────────────────────────

    def _open_folder(self, field: str) -> None:
        """설정의 경로 필드 하나를 OS 파일 탐색기로 연다 (F5/F6/F7).

        옵션 → 폴더에서 쓰는 것과 같은 헬퍼를 재사용한다 — 폴더가 없으면 만들고,
        열지 못하면 경고를 띄운다.
        """
        open_in_file_manager(getattr(self._settings, field), self._i18n.get_text, parent=self)

    # ── M3: Gallery View ─────────────────────────────────

    def _on_open_gallery(self) -> None:
        """Gallery 뷰를 별도 윈도우로 연다."""
        gallery_dir = str(self._settings.gallery_dir_path())
        if self._gallery_view is None:
            self._gallery_view = GalleryView(
                save_dir=gallery_dir,
                i18n=self._i18n,
                parent=self,
            )
            self._gallery_view.reuse_requested.connect(self._on_gallery_reuse)
            self._gallery_view.settings_reused.connect(self.apply_reusable)
            self._gallery_view.send_to_i2i.connect(self._send_to_i2i)
            self._gallery_view.send_to_enhance.connect(self._send_to_enhance)
            self._gallery_view.images_deleted.connect(self._on_gallery_deleted)
            self._gallery_view.setWindowTitle(self._i18n.get_text("menu.gallery_view"))
            self._gallery_view.setMinimumSize(600, 400)

        # 옵션에서 폴더를 바꿨을 수 있다 — 열 때마다 설정을 따라간다.
        # (창 안에서 고른 폴더는 설정을 덮어쓰지 않으므로 여기서 되돌아온다.)
        self._gallery_view.set_directory(gallery_dir)
        self._gallery_view.show()
        self._gallery_view.raise_()

    def _on_gallery_reuse(self, path: str) -> None:
        """Gallery에서 Reuse Settings 요청 시 기존 apply_reusable로 위임."""
        self.open_image_info(path)

    def _send_to_i2i(self, path: str) -> None:
        """갤러리에서 고른 이미지를 i2i 원본으로 — 패널이 꺼져 있으면 켠다."""
        if not self.image_source_action.isEnabled():
            return  # 지금 모델이 i2i를 지원하지 않는다
        self.image_source_action.setChecked(True)
        self.image_source.load_image(path)

    def _send_to_enhance(self, path: str) -> None:
        """갤러리에서 고른 이미지를 강화 원본으로 — 패널이 꺼져 있으면 켠다."""
        if not self.enhance_action.isEnabled():
            return
        self.enhance_action.setChecked(True)
        self.enhance_panel.load_image(path)

    def _on_gallery_deleted(self, paths: list) -> None:
        """갤러리에서 지운 이미지는 히스토리 줄에서도 뺀다 (없는 파일을 가리키지 않게)."""
        removed = [path for path in paths if self._result_history.remove(path)]
        if not removed:
            return
        self._sync_history_strip()
        current = self._result_history.current
        if current is not None:
            self._show_history_entry(current)

    # ── 아티스트 조합 편집 ───────────────────────────────

    def _on_open_artist_combos(self) -> ArtistComboDialog:
        """아티스트 조합 편집 창 (모드리스). 저장하면 생성 엔진이 조합을 다시 읽는다."""
        if self._artist_combo_dialog is None:
            dialog = ArtistComboDialog(self._settings.artist_combos_dir, self._i18n, self)
            dialog.groups_changed.connect(
                lambda: self._service.reload_artist_combos(self._settings.artist_combos_dir)
            )
            dialog.insert_requested.connect(self._insert_into_prompt)
            self._artist_combo_dialog = dialog
        dialog = self._artist_combo_dialog
        dialog.set_directory(self._settings.artist_combos_dir)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _insert_into_prompt(self, text: str) -> None:
        """메인 프롬프트의 커서 자리에 글자를 넣는다 (조합 자리표시자 등)."""
        self.prompt_tabs.setCurrentIndex(0)
        self.prompt_edit.insertPlainText(text)
        self.prompt_edit.setFocus()

    # ── 씬 큐 ────────────────────────────────────────────

    def _on_open_scene_queue(self) -> SceneQueueDialog:
        """씬 에디터 창 (모드리스). 띄워 둔 채 메인 창에서 설정을 고쳐 씬으로 담는다."""
        if self._scene_queue_dialog is None:
            dialog = SceneQueueDialog(
                self._i18n,
                self._scene_capture,
                default_dir=self._settings.presets_dir,
                decorate_editor=self._decorate_scene_editor,
                preview=self._preview_scene_prompt,
                parent=self,
            )
            dialog.apply_requested.connect(lambda data: self._apply_scene_settings(data))
            dialog.run_requested.connect(self.start_scene_queue)
            self._scene_queue_dialog = dialog
        dialog = self._scene_queue_dialog
        dialog.set_can_run(not self._is_running and self._logged_in)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _decorate_scene_editor(self, edit: QPlainTextEdit) -> Callable[[], None]:
        """씬 에디터의 프롬프트 편집기에도 메인 창과 같은 자동완성을 붙인다. 떼는 함수를 돌려준다."""
        self._attach_completer(edit)

        def detach() -> None:
            dropdown = self._completer_dropdowns.pop(edit, None)
            if dropdown is not None:
                dropdown.detach()

        return detach

    def _preview_scene_prompt(self, text: str) -> str:
        """와일드카드·랜덤 문법을 한 번 전개해 본다 (생성 때와 같은 폴더·순서)."""
        return expand_preview(
            text,
            wildcards_dir=self._settings.wildcards_dir,
            artist_combos_dir=self._settings.artist_combos_dir,
        )

    def _scene_capture(self) -> dict:
        """지금 화면의 생성 설정 — `파일 → 설정 저장`이 쓰는 것과 같은 모양 (시드는 빼고)."""
        return settings_file.to_dict(self._get_current_preset_config())

    def _apply_scene_settings(self, data: dict, source: str = "") -> bool:
        """씬의 설정을 화면에 적용한다 (세팅 파일을 불러올 때와 같은 길 — 잠금 구간이 남는다)."""
        defaults = self._get_current_preset_config().model_dump()
        try:
            loaded = settings_file.from_dict(data, defaults=defaults, source=source)
        except PresetError as e:
            QMessageBox.warning(self, self._i18n.get_text("errors.title"), self._preset_error_text(e))
            return False
        self._on_preset_loaded(loaded.preset)
        return True

    def start_scene_queue(self, scene_set: SceneSet) -> int:
        """씬 큐를 돌린다. 시작한 총 장수를 돌려준다 (시작하지 못했으면 0).

        씬마다 `결과 폴더/<씬 이름>/`에 저장한다 (`한 폴더에 저장`이면 모두
        `결과 폴더/<세트 이름>/`). 순서는 `scene_set.interleave`가 정한다 —
        차례로(씬을 하나씩 다 뽑고 다음) 또는 번갈아(한 장씩 돌아가며).
        """
        tr = self._i18n.get_text
        if self._is_running or not self._logged_in:
            return 0
        steps = plan_steps(scene_set.scenes, interleave=scene_set.interleave)
        total = total_images(steps)
        if not steps:
            QMessageBox.information(self, tr("errors.warning"), tr("scene_queue.nothing_to_run"))
            return 0
        # 고정 시드로 여러 장을 뽑으면 같은 그림만 반복된다 (연속 생성과 같은 규칙).
        if total > 1 and not self.seed_random_check.isChecked():
            QMessageBox.warning(self, tr("errors.title"), tr("errors.fixed_seed_batch"))
            return 0
        self._scene_run = list(scene_set.scenes)
        self._scene_run_set = scene_set
        self._scene_queue.start(steps)
        if not self._advance_scene_queue():
            self._scene_queue.reset()
            return 0
        return total

    def _advance_scene_queue(self) -> bool:
        """다음 씬을 화면에 적용하고 그 씬의 잡을 시작한다. 시작했으면 True."""
        step = self._scene_queue.next_step()
        if step is None:
            return False
        scene = self._scene_run[step.scene_index]
        if not self._apply_scene_settings(scene.settings, scene.name):
            return False
        job = self.build_job(count=step.count)
        folder = scene_queue.scene_folder(self._scene_run_set, scene)
        job = dataclasses.replace(job, save_dir=str(Path(job.save_dir) / folder))
        try:
            self._service.start(job)
        except RuntimeError:
            return False
        self._scene_name = scene.name
        self._running_request = job.request
        self._set_running(True)
        self.status_label.setText(self._scene_status(1, step.count))
        return True

    def _scene_status(self, index: int, total: int) -> str:
        """`씬 큐 2/5 · 이름 (3/10)` — 몇 번째 잡의 몇 번째 장인지."""
        queue = self._scene_queue
        return self._i18n.get_text(
            "statusbar.scene_progress", queue.position + 1, queue.step_count, self._scene_name, index, total
        )

    def _advance_scene_queue_after_delay(self) -> None:
        """씬 사이 간격 대기 후 호출 — 그사이 중지됐으면 큐를 끝낸다."""
        if not shiboken6.isValid(self):
            return
        queue = self._scene_queue
        if not queue.active:
            return
        if queue.stop_requested or not self._advance_scene_queue():
            queue.reset()
            self._set_running(False)
            tr = self._i18n.get_text
            key = "statusbar.job_stopped" if queue.stop_requested else "statusbar.job_finished"
            self.status_label.setText(tr(key, queue.completed))
            self._notify_finished()

    # ── 전체 백업 ────────────────────────────────────────

    def _backup_locations(self) -> BackupLocations:
        """백업이 읽고 쓰는 자리 — 전부 지금 설정된 폴더다."""
        s = self._settings
        data_dir = Path(platformdirs.user_data_dir(APP_NAME))
        return BackupLocations(
            settings_file=system_settings_path(),
            presets_dir=Path(s.presets_dir),
            wildcards_dir=Path(s.wildcards_dir),
            artist_combos_dir=Path(s.artist_combos_dir),
            data_files=(
                # 모듈을 거쳐 부른다 — 테스트가 이 함수들을 임시 폴더로 바꿔 끼운다
                scene_queue.default_queue_path(),
                gallery_search.default_favorites_path(),
                data_dir / LLM_PROMPTS_FILENAME,
                data_dir / "credit_costs.json",
            ),
            arena_file=Path(s.arena_dir) / ARENA_DATA_FILENAME,
        )

    def _on_backup_export(self) -> None:
        """파일 → 백업 내보내기. 고른 구획을 zip 하나로 쓴다."""
        tr = self._i18n.get_text
        dialog = BackupDialog(self._i18n, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            tr("backup.export_title"),
            str(Path.home() / suggested_name()),
            f"{tr('backup.file_filter')} (*.zip)",
        )
        if path:
            self.export_backup_file(Path(path), dialog.sections())

    def export_backup_file(self, path: Path, sections: set[str]) -> bool:
        """고른 구획을 `path`에 쓴다. 성공하면 True."""
        tr = self._i18n.get_text
        try:
            # 설정 파일은 종료할 때만 쓰인다 — 지금 화면 값이 백업에 들어가도록 먼저 내려쓴다.
            save_settings(self.settings_to_save())
            result = create_backup(path, self._backup_locations(), sections, app_version=__version__)
        except (BackupError, OSError) as e:
            QMessageBox.warning(self, tr("errors.title"), tr("backup.err_write_failed", e))
            return False
        QMessageBox.information(self, tr("backup.export_title"), tr("backup.export_done", result.total, path))
        return True

    def _on_backup_import(self) -> None:
        """파일 → 백업 가져오기. 지금 설정된 폴더로 푼다 (설정은 다음 실행부터)."""
        tr = self._i18n.get_text
        path, _ = QFileDialog.getOpenFileName(
            self, tr("backup.import_title"), str(Path.home()), f"{tr('backup.file_filter')} (*.zip)"
        )
        if not path:
            return
        try:
            manifest = read_manifest(Path(path))
        except BackupError:
            QMessageBox.warning(self, tr("errors.title"), tr("backup.err_not_a_backup", ""))
            return
        dialog = BackupDialog(self._i18n, counts=manifest["counts"], parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.restore_backup_file(Path(path), dialog.sections(), overwrite=dialog.overwrite)

    def restore_backup_file(self, path: Path, sections: set[str], *, overwrite: bool) -> bool:
        """백업을 풀고, 풀린 파일을 쓰는 곳들이 다시 읽게 한다. 성공하면 True."""
        tr = self._i18n.get_text
        try:
            result = restore_backup(path, self._backup_locations(), sections, overwrite=overwrite)
        except BackupError as e:
            QMessageBox.warning(self, tr("errors.title"), tr(f"backup.err_{e.code}", e.detail))
            return False

        if SECTION_ARTIST_COMBOS in result.counts:
            self._service.reload_artist_combos(self._settings.artist_combos_dir)
            if self._artist_combo_dialog is not None:
                self._artist_combo_dialog.reload()
        if SECTION_APP_DATA in result.counts:
            # 씬 큐·즐겨찾기 파일이 바뀌었다. 떠 있는 창은 옛 내용을 들고 있다가 다음 저장 때
            # 방금 푼 파일을 덮어쓰므로, 닫고 다음에 열 때 새로 읽게 한다.
            for name in ("_scene_queue_dialog", "_gallery_view"):
                window = getattr(self, name)
                if window is not None:
                    window.close()
                    window.deleteLater()
                    setattr(self, name, None)
            self._credit_estimator.load()
            self._refresh_cost_estimate()
        if SECTION_ARENA in result.counts and self._arena is not None:
            self._arena.reload(self._settings.arena_dir)

        lines = [tr("backup.import_done", result.total, result.skipped)]
        if result.settings is not None:
            self._restored_settings = merge_restored_settings(result.settings, self._settings)
            lines.append(tr("backup.import_restart"))
        if result.rejected:
            lines.append(tr("backup.import_rejected", result.rejected))
        QMessageBox.information(self, tr("backup.import_title"), "\n\n".join(lines))
        return True

    def settings_to_save(self) -> AppSettings:
        """종료할 때 저장할 설정 — 보통은 화면 값, 백업에서 설정을 가져왔으면 그 설정.

        화면 값은 어느 쪽이든 모은다 (`collect_settings`가 창 크기·분할 폭도 함께 내려쓴다).
        """
        current = self.collect_settings()
        return self._restored_settings if self._restored_settings is not None else current

    # ── NAI 프롬프트 어시스턴트 (WD 태거 + LM Studio 통합) ──

    def _on_open_assistant(self) -> None:
        """통합 프롬프트 어시스턴트 창을 **모드리스로** 연다.

        모달이 아니라서 창이 떠 있는 동안에도 메인 창에서 프롬프트를 고치고 생성을 돌릴
        수 있다 — LLM이 뽑아 준 문장을 보면서 손으로 다듬는 것이 원래 쓰임새다. 이미 떠
        있으면 새로 만들지 않고 앞으로 가져온다.

        LM Studio(`lmstudio`)를 쓸 수 없으면 창을 여는 대신 이유를 알린다. WD 태거는
        런타임/모델이 없어도 창은 열되(다른 모드는 쓸 수 있으므로) WD 모드만 잠근다.
        """
        if self._assistant_dialog is not None and self._assistant_dialog.isVisible():
            self._assistant_dialog.raise_()
            self._assistant_dialog.activateWindow()
            return
        from ..core.llm.lmstudio_client import LMStudioConfig
        from ..core.llm.lmstudio_client import runtime_error as llm_runtime_error

        tr = self._i18n.get_text

        failure = llm_runtime_error()
        if failure:
            logger.warning("LM Studio runtime unavailable: %s", failure)
            QMessageBox.information(
                self, tr("menu.prompt_assistant"), tr("lmstudio.err_not_installed", failure)
            )
            return

        from ..core.llm.prompt_config import load_prompt_config_or_default
        from .assistant_dialog import AssistantDialog

        cfg = self._settings.lmstudio
        # 항목별 지시문 세트 (옵션 → LLM에서 지정한 JSON). 읽지 못하면 내장 기본 문안으로
        # 계속 가되, 왜 안 먹었는지는 알려 준다 — 조용히 무시하면 편집한 파일이 반영되지
        # 않는 이유를 사용자가 알 길이 없다.
        prompts, prompt_error = load_prompt_config_or_default(cfg.prompt_config_path)
        if prompt_error:
            QMessageBox.warning(
                self,
                tr("menu.prompt_assistant"),
                tr("options.llm_prompt_config_error", prompt_error),
            )
        config = LMStudioConfig(
            host=cfg.host,
            model=cfg.model,
            timeout=cfg.timeout_seconds,
            style=cfg.default_style,
            system_prompt=cfg.system_prompt,
            prompts=prompts,
        )
        factory, reason, wd_models, wd_model = self._wd_tagger_factory()
        dialog = AssistantDialog(
            config=config,
            i18n=self._i18n,
            wd_tagger_factory=factory,
            wd_unavailable_reason=reason,
            wd_models=wd_models,
            wd_model=wd_model,
            default_apply_mode=cfg.default_apply_mode,
            default_style=cfg.default_style,
            default_mode=cfg.default_mode,
            default_length=cfg.default_length,
            parent=self,
        )
        dialog.prompt_ready.connect(self._on_assistant_prompt_ready)
        dialog.wd_model_changed.connect(self._on_assistant_wd_model_changed)
        # 닫힌 창은 버리고 다시 만든다 — 그래야 그 사이 옵션에서 바꾼 LM Studio 설정이
        # 다음에 열 때 반영된다.
        if self._assistant_dialog is not None:
            self._assistant_dialog.deleteLater()
        self._assistant_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _wd_tagger_factory(self):
        """(factory, reason, 모델 목록, 고른 모델) 반환.

        WD를 쓸 수 있으면 factory는 모델 이름을 받아 태거를 만드는 콜러블이고, 아니면 None과
        이유를 준다. 모델 목록은 모델 폴더에 설치된 것(어시스턴트 창의 WD 모델 콤보)이고,
        고른 모델은 옵션의 `wd14_model` — 비었거나 없으면 폴더에서 고른 것이다.

        태거 생성을 지연 콜러블로 넘기는 이유: 창을 열 때가 아니라 WD 모드에서 실제로
        생성을 누를 때 ONNX 세션을 만들도록 해, LLM만 쓰는 사용자는 비용을 치르지 않는다.
        """
        from ..core.wd14_tagger import installed_models, resolve_model_files, runtime_error

        tr = self._i18n.get_text
        directory = self._settings.wd14_dir_path()
        models = installed_models(directory)
        failure = runtime_error()
        if failure:
            return None, tr("errors.wd14_runtime_missing", failure), models, ""

        model_path, tags_path = resolve_model_files(directory, self._settings.wd14_model)
        if model_path is None or tags_path is None:
            missing = "*.onnx" if model_path is None else "*.csv"
            return None, tr("errors.wd14_model_missing", missing, str(directory)), models, ""

        from ..core.wd14_tagger import WD14Error, WD14Tagger

        def factory(name: str) -> WD14Tagger:
            model, tags = resolve_model_files(directory, name)
            if model is None or tags is None:
                raise WD14Error(tr("errors.wd14_model_missing", name or "*.onnx", str(directory)))
            return WD14Tagger(model_path=model, tags_path=tags)

        return factory, "", models, model_path.stem

    def _on_assistant_wd_model_changed(self, name: str) -> None:
        """어시스턴트 창에서 고른 WD 모델을 옵션에도 남긴다 (다음에 열 때 그대로)."""
        self._settings.wd14_model = name

    def _on_assistant_prompt_ready(self, prompt: str, negative: str, mode: str) -> None:
        """생성된 프롬프트를 프롬프트/네거티브 칸에 반영한다 (mode: append|replace)."""
        from ..core.llm.prompt_apply import apply_generated_prompt

        if prompt:
            self.prompt_edit.setPlainText(
                apply_generated_prompt(self.prompt_edit.toPlainText(), prompt, mode)
            )
        if negative:
            self.negative_edit.setPlainText(
                apply_generated_prompt(self.negative_edit.toPlainText(), negative, mode)
            )
            self.prompt_tabs.show_negative()

    # ── 설정 파일 저장 / 불러오기 (V4 방식) ────────────────

    def _settings_file_filter(self) -> str:
        """설정 파일 대화상자의 형식 필터 (지금 언어로)."""
        tr = self._i18n.get_text
        return f"{tr('menu.settings_file_filter')} (*.json *.txt);;{tr('menu.all_files_filter')} (*)"

    def _preset_error_text(self, error: PresetError) -> str:
        """설정 파일 오류를 지금 언어로. 번역 키가 없는 오류는 원문 그대로."""
        if error.i18n_key:
            return self._i18n.get_text(error.i18n_key, *error.i18n_args)
        return str(error)

    def _on_save_settings_file(self) -> None:
        """현재 생성 설정을 파일 하나로 저장한다 (Ctrl+S)."""
        tr = self._i18n.get_text
        path, _ = QFileDialog.getSaveFileName(
            self,
            tr("menu.save_settings"),
            str(Path(self._settings.presets_dir) / "settings.json"),
            self._settings_file_filter(),
        )
        if not path:
            return
        seed = None if self.seed_random_check.isChecked() else self._seed_value()
        try:
            settings_file.save(Path(path), self._get_current_preset_config(), seed)
        except OSError as e:
            QMessageBox.warning(self, tr("errors.title"), f"{tr('menu.save_settings')}\n\n{e}")
            return
        self.status_label.setText(tr("menu.save_settings"))

    def _on_load_settings_file(self) -> None:
        """파일에서 생성 설정을 불러온다 (Ctrl+O). V4가 저장한 .txt도 읽는다."""
        tr = self._i18n.get_text
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("menu.load_settings"),
            self._settings.presets_dir,
            self._settings_file_filter(),
        )
        if not path:
            return

        # 파일에 없는 항목은 지금 화면 값을 그대로 둔다 — V4 파일은 버전마다 담는 항목이
        # 달라서(오래된 것은 `model`조차 없다) 모델 기본값만으로는 필수 항목이 빈다.
        defaults = self._get_current_preset_config().model_dump()
        try:
            loaded = settings_file.load(Path(path), defaults=defaults)
        except PresetError as e:
            QMessageBox.warning(self, tr("errors.title"), self._preset_error_text(e))
            return

        self._on_preset_loaded(loaded.preset)
        if loaded.seed is not None:
            self.seed_random_check.setChecked(False)
            self.seed_edit.setText(str(loaded.seed))

    # ── M3: Presets ──────────────────────────────────────

    # ── 그림체 아레나 ────────────────────────────────────

    def arena_service(self) -> ArenaService:
        """아레나 서비스 (없으면 지금 만든다).

        폴더 경로가 옵션에서 바뀌었으면 그 폴더의 데이터로 갈아 끼운다.
        """
        if self._arena is None:
            store = ArenaStore(self._settings.arena_dir)
            store.ensure_dirs()
            self._arena = ArenaService(self._service, store)
            self._arena.store.prune_missing_images(self._arena.state)
        elif str(self._arena.store.base_dir) != self._settings.arena_dir:
            self._arena.reload(self._settings.arena_dir)
        return self._arena

    def arena_base_request(self) -> GenerationRequest:
        """아레나가 쓸 기본 요청 — 지금 메인 창에 잡혀 있는 설정 그대로.

        작가 블록은 여기 없다. 아레나가 조합마다 프롬프트에 끼워 넣는다.
        강화(업스케일)는 빼고 만든다 — 습작 한 장에 배율까지 얹을 이유가 없다.
        Precise Reference도 뺀다 — 작가 조합을 비교하는 자리라 스타일 레퍼런스가 끼면 비교가
        흐려지고, 습작 장마다 레퍼런스 Anlas가 든다.
        """
        return dataclasses.replace(self.build_job(1, enhance=False).request, character_refs=())

    def _on_open_arena(self) -> None:
        """그림체 아레나를 연다 (없으면 만들고, 있으면 앞으로 가져온다)."""
        if self._arena_dialog is None:
            self._arena_dialog = ArenaDialog(
                self._i18n,
                self._settings,
                self.arena_service(),
                self.arena_base_request,
                self,
            )
            self._arena_dialog.prompt_selected.connect(self._on_arena_prompt_selected)
            self._arena_dialog.finale_requested.connect(self.start_arena_finale)
        dialog = self._arena_dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _on_arena_prompt_selected(self, block: str) -> None:
        """아레나에서 고른 조합을 메인 프롬프트 앞에 붙인다."""
        current = self.prompt_tabs.prompt().strip()
        self.prompt_tabs.set_prompt(f"{block}, {current}" if current else block)
        self.status_label.setText(self._i18n.get_text("arena.sent_to_prompt"))

    def start_arena_finale(self, combos: list, per_combo: int) -> int:
        """아레나 통계 결산 — 순위대로 조합마다 몇 장씩 뽑는다.

        아레나가 아니라 **메인 창의 생성 경로**로 돌린다. 그래야 결과가 결과
        폴더에 쌓이고 갤러리·결과 미리보기에도 뜬다 — 아레나 폴더의 습작과는
        자리가 다르다. `폴더 강화`와 같은 방식으로, 장마다 요청을 새로 만든다.

        Returns:
            실제로 시작한 장수 (시작하지 못했으면 0).
        """
        tr = self._i18n.get_text
        total = finale_total(combos, per_combo)
        if not combos or total < 1:
            return 0
        if self._service.is_running:
            QMessageBox.information(self, tr("errors.warning"), tr("arena.finale_busy"))
            return 0

        job = self.build_job(count=total, enhance=False)
        arena = self._settings.arena
        provider = build_finale_provider(
            dataclasses.replace(job.request, character_refs=()),  # arena_base_request와 같은 이유
            combos,
            per_combo,
            insert_position=arena.insert_position,
            use_prefix=arena.use_prefix,
        )
        job = dataclasses.replace(
            job,
            request_provider=provider,
            randomize_resolution=False,
            resolution_choices=(),
        )
        self._start_job(job)
        self.status_label.setText(tr("arena.finale_started").format(len(combos), total))
        return total

    def _on_open_presets(self) -> None:
        """Preset Manager 다이얼로그를 연다."""
        dialog = PresetManagerDialog(
            store=self._preset_store,
            get_current_config=self._get_current_preset_config,
            i18n=self._i18n,
            parent=self,
        )
        dialog.preset_loaded.connect(self._on_preset_loaded)
        dialog.exec()

    def _get_current_preset_config(self) -> GenerationPreset:
        """현재 UI 상태를 GenerationPreset으로 변환 (프리셋 저장용)."""
        spec = self.current_spec()
        size = self.resolution_panel.size()
        group = self.resolution_panel.current_group()
        return GenerationPreset(
            name="",  # 저장 시 입력받음
            model=spec.key,
            width=size[0],
            height=size[1],
            resolution_group=group.value if group is not None else "",
            steps=self.steps_spin.value(),
            cfg_scale=self.cfg_spin.value(),
            cfg_rescale=self.rescale_spin.value(),
            sampler=self.sampler_combo.currentText(),
            scheduler=self.scheduler_combo.currentText(),
            quality_tags=self.quality_check.isChecked(),
            uc_preset=self.uc_preset_combo.currentData() or "heavy",
            prompt=self.prompt_edit.toPlainText(),
            negative_prompt=self.negative_edit.toPlainText(),
            characters=[
                CharacterPromptPreset(prompt=c.prompt, uc=c.uc, center_x=c.center_x, center_y=c.center_y)
                for c in self.character_prompts.captions()
            ],
            use_coords=self.character_prompts.use_coords(),
            manual_position_override=self.character_prompts.manual_position_override(),
        )

    def _on_preset_loaded(self, preset: GenerationPreset) -> None:
        """프리셋을 UI에 원자적으로 적용한다.

        model이 빈 문자열이면 알 수 없는 모델 — 모델 셀렉터는 변경하지 않는다.
        """
        # Model (빈 문자열 = 알 수 없는 모델, 스킵)
        if preset.model:
            idx = self.model_combo.findData(preset.model)
            if idx >= 0:
                self.model_combo.setCurrentIndex(idx)

        # Resolution (등급까지 — 세팅별 연속 생성이 파일을 갈아 끼울 때 커스텀 등급을 잃지 않는다)
        self._select_resolution(preset.width, preset.height, preset.resolution_group)

        # Sampler / scheduler
        sampler_idx = self.sampler_combo.findText(preset.sampler)
        if sampler_idx >= 0:
            self.sampler_combo.setCurrentIndex(sampler_idx)
        scheduler_idx = self.scheduler_combo.findText(preset.scheduler)
        if scheduler_idx >= 0:
            self.scheduler_combo.setCurrentIndex(scheduler_idx)

        # Numeric fields
        self.steps_spin.setValue(preset.steps)
        self.cfg_spin.setValue(preset.cfg_scale)
        self.rescale_spin.setValue(preset.cfg_rescale)

        # UC preset / quality tags
        uc_idx = self.uc_preset_combo.findData(preset.uc_preset)
        if uc_idx >= 0:
            self.uc_preset_combo.setCurrentIndex(uc_idx)
        self.quality_check.setChecked(preset.quality_tags)

        # Prompts — `<lock>` 구간은 불러온 값 앞에 남는다 (core/prompt_lock.py)
        if preset.prompt:
            self.prompt_edit.setPlainText(apply_locked(self.prompt_edit.toPlainText(), preset.prompt))
        if preset.negative_prompt:
            self.negative_edit.setPlainText(
                apply_locked(self.negative_edit.toPlainText(), preset.negative_prompt)
            )

        # Characters (Bug fix: 프리셋에 캐릭터 프롬프트가 없으면 기존 캐릭터도 정리한다 — 원자적 적용)
        self.character_prompts.load_captions(self._locked_characters(preset.characters))
        self.character_prompts.set_use_coords(preset.use_coords)
        self.character_prompts.set_manual_position_override(preset.manual_position_override)
        self._lock_fixed_settings()

        self.status_label.setText(self._i18n.get_text("menu.preset_applied"))

    def _locked_characters(self, loaded: list[CharacterPromptPreset]) -> tuple[CharacterCaption, ...]:
        """불러온 캐릭터 목록에 지금 슬롯들의 잠금 구간을 슬롯 번호끼리 얹는다.

        불러온 설정에 없는 자리의 잠긴 슬롯은 지금 슬롯의 위치를 그대로 쓴다.
        """
        slots = self.character_prompts.slots
        merged = apply_locked_characters(
            [(slot.prompt_edit.toPlainText(), slot.uc_edit.toPlainText()) for slot in slots],
            [(c.prompt, c.uc) for c in loaded],
        )
        captions = []
        for index, (prompt, uc) in enumerate(merged):
            if index < len(loaded):
                center_x, center_y = loaded[index].center_x, loaded[index].center_y
            else:
                center_x, center_y = slots[index].center
            captions.append(CharacterCaption(prompt=prompt, uc=uc, center_x=center_x, center_y=center_y))
        return tuple(captions)

    # ── M3: Credit Gauge 업데이트 ────────────────────────

    def _update_credit_gauge(self, current_percent: int) -> None:
        """크레딧 게이지를 현재 해상도/스텝 기준으로 갱신."""
        size = self.target_size()
        steps = self.steps_spin.value()
        self._credit_gauge.update_display(current_percent, size[0], size[1], steps)
        self._credit_gauge.setVisible(True)

    # ── ModelSpec → 콤보 ─────────────────────────────────

    def _populate_models(self) -> None:
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for key, spec in MODEL_REGISTRY.items():
            if not spec.ui_visible:  # V4 계열은 레지스트리에만 남기고 UI에서는 감춘다
                continue
            self.model_combo.addItem("", userData=key)
        self._refresh_model_labels()
        self.model_combo.blockSignals(False)

    def _refresh_model_labels(self) -> None:
        """모델 콤보 항목 이름·툴팁 (고정 설정 모델은 번역된 '절약 모드' 표시가 붙는다)."""
        tr = self._i18n.get_text
        for i in range(self.model_combo.count()):
            spec = get_spec(self.model_combo.itemData(i))
            label = spec.api_name
            tooltip = ""
            if spec.has_fixed_settings:
                label += f" — {tr('ui.model_medium_label')}"
                tooltip = tr("ui.model_medium_tooltip")
            if spec.incomplete:
                label += " ⚠"
            self.model_combo.setItemText(i, label)
            self.model_combo.setItemData(i, tooltip, Qt.ItemDataRole.ToolTipRole)

    def current_spec(self) -> ModelSpec:
        return get_spec(self.model_combo.currentData())

    def _knowledge_model(self) -> str:
        """태그 지식 지표가 물을 모델 API 이름. 고른 모델이 없으면 ""(묻지 않는다).

        입력 중에 불리므로 `current_spec()`처럼 예외를 던지면 안 된다 — 콤보가 비어 있는
        순간(모델 목록을 다시 채우는 중 등)에도 타자는 계속된다.
        """
        key = self.model_combo.currentData()
        return get_spec(key).api_name if key in MODEL_REGISTRY else ""

    def _select_resolution(self, width: int, height: int, group: str = "") -> bool:
        """해상도 패널에 (w, h)를 적용한다.

        반환값은 적용된 크기가 선택 가능 목록에 있는지 — 없으면 패널이 `직접 입력`으로
        표시한다 (Req 10.10). 크기 자체는 어느 경우에도 그대로 적용된다.

        `group`은 저장해 둔 등급 이름이다 (""이면 크기로 되짚는다). 등급 간 중복 크기
        때문에 크기만으로는 `Custom`을 되살릴 수 없어, 저장된 값이 있으면 함께 넘긴다.
        """
        self.resolution_panel.set_size(width, height)
        self.resolution_panel.set_group(parse_group(group))
        return self.resolution_panel.current_group() is not None

    def _rebuild_resolution_catalog(self) -> None:
        """모델 스펙 + 옵션 설정으로 선택 가능 해상도를 다시 만든다 (Req 5.9, 5.10)."""
        catalog = ResolutionCatalog.from_settings(self.current_spec(), self._settings)
        self.resolution_panel.set_catalog(catalog)

    # ── 레이아웃 (보기 메뉴) ──────────────────────────────

    def _on_toggle_result_panel(self, visible: bool) -> None:
        """결과 패널을 접어 입력 패널을 넓게 쓴다."""
        self.result_panel.setVisible(visible)
        if visible and self._splitter.sizes()[1] == 0:
            self._splitter.setSizes(list(SPLITTER_SIZES))

    def _on_narrow_panel_toggled(self, narrow: bool) -> None:
        """입력 패널을 최소 폭으로 접거나, 접기 직전 폭으로 되돌린다 (F9)."""
        sizes = self._splitter.sizes()
        total = sum(sizes)
        if narrow:
            self._wide_splitter_sizes = list(sizes)
            self._splitter.setSizes([LEFT_PANEL_MIN_WIDTH, max(0, total - LEFT_PANEL_MIN_WIDTH)])
            return
        restored = self._wide_splitter_sizes or list(SPLITTER_SIZES)
        self._wide_splitter_sizes = None
        # 창 크기가 그사이 바뀌었을 수 있으므로 저장해 둔 비율로 되돌린다.
        scale = total / max(1, sum(restored))
        self._splitter.setSizes([max(1, round(size * scale)) for size in restored])

    def reset_layout(self) -> None:
        """창 크기와 분할 비율을 기본값으로 되돌린다 (패널을 잃어버렸을 때 복구용).

        모든 접이식 섹션도 접힘 상태로 되돌린다 (Req 12.3) — `toggled`를 타고
        `settings.ui`까지 반영된다. 섹션 순서·생성 바 자리도 기본으로 돌아간다
        (잠금 상태는 그대로 둔다 — 배치가 아니라 조작 모드다).
        """
        self.result_panel_action.setChecked(True)
        self.result_panel.setVisible(True)
        self._wide_splitter_sizes = None
        self.narrow_panel_action.setChecked(False)
        if self.isMaximized() or self.isFullScreen():
            self.showNormal()
        self.resize(*WINDOW_SIZE)
        self._splitter.setSizes(list(SPLITTER_SIZES))
        self.ai_section.set_expanded(False)
        self.character_prompts.set_position_panel_expanded(True)
        self.section_list.reset_order()
        self.generate_dock.set_edge(EDGE_BOTTOM)

    def target_size(self) -> tuple[int, int]:
        """실제로 생성될 크기 — i2i/인페인팅/강화면 원본 이미지가 정한다."""
        locked = self.locked_size()
        return locked if locked is not None else self.resolution_panel.size()

    def locked_size(self) -> tuple[int, int] | None:
        """해상도 입력을 잠그는 크기 — 원본 이미지가 크기를 정하는 경우에만 값이 있다.

        강화는 배율에 따라 원본보다 큰 해상도에서 확산이 돌 수 있으므로(1.5x),
        원본 크기가 아니라 계획의 확산 크기를 쓴다.
        """
        enhance_size = self.enhance_panel.diffusion_size()
        if enhance_size is not None:
            return enhance_size
        return self.image_source.size

    def _sync_position_aspect(self) -> None:
        """캐릭터 위치 캔버스를 생성 해상도 비율로 맞춘다."""
        self.character_prompts.set_aspect(*self.target_size())

    # ── 스플리터 상태 저장·복원 (좌·우 메인 스플리터) ─────

    _MAIN_SPLITTER_KEY = "ui/main_splitter"
    _GEOMETRY_KEY = "ui/main_window_geometry"

    def _save_splitters(self) -> None:
        """스플리터 상태를 QSettings에 저장한다."""
        self._qsettings.setValue(self._MAIN_SPLITTER_KEY, self._splitter.saveState())

    def _restore_splitters(self) -> None:
        """QSettings에서 스플리터 상태를 복원한다."""
        main_state = self._qsettings.value(self._MAIN_SPLITTER_KEY)
        if main_state is not None:
            self._splitter.restoreState(main_state)

    def _save_window_geometry(self) -> None:
        """창 크기·위치를 QSettings에 저장한다."""
        self._qsettings.setValue(self._GEOMETRY_KEY, self.saveGeometry())

    def _restore_window_geometry(self) -> bool:
        """QSettings에 저장된 크기·위치가 있으면 복원한다. 복원했으면 True."""
        state = self._qsettings.value(self._GEOMETRY_KEY)
        if state is None:
            return False
        return bool(self.restoreGeometry(state))

    def _on_resolution_changed(self) -> None:
        """해상도가 바뀌면 캐릭터 위치 캔버스 비율을 다시 맞춘다 (Req 10.14).

        크레딧 경고 표시는 패널이 스스로 처리한다.
        """
        self._sync_position_aspect()
        self._push_live_resolution()
        self._refresh_cost_estimate()

    def _on_image_source_changed(self) -> None:
        """i2i / 인페인팅 원본이 있으면 해상도 입력을 잠근다 (Req 10.13).

        생성 크기는 원본 이미지 크기를 따르므로(`target_size`), 패널이 그 사실을 문구로
        알리고 입력란을 비활성화한다.

        인페인팅(마스크 있음)이면 Precise Reference 패널에도 알린다 — V5는 둘을 함께 보낼 수
        없어, 그동안 패널이 레퍼런스를 요청에서 빼고 이유를 보여 준다.
        """
        self.precise_reference.set_inpainting(self.image_source.action() == "infill")
        self._refresh_resolution_lock()

    def _refresh_resolution_lock(self) -> None:
        """원본 이미지가 크기를 정하고 있으면 해상도 입력을 잠근다 (Req 10.13)."""
        size = self.locked_size()
        self.resolution_panel.set_source_locked(size is not None, size)
        self._sync_position_aspect()
        self._push_live_resolution()
        self._refresh_cost_estimate()

    def _on_enhance_changed(self) -> None:
        """강화 원본·배율이 바뀌면 잠긴 해상도 표시를 다시 맞춘다."""
        self._refresh_resolution_lock()

    def _on_image_source_toggled(self, on: bool) -> None:
        """i2i와 강화는 둘 다 img2img 요청을 만든다 — 한 번에 하나만 켠다."""
        if on and self.enhance_action.isChecked():
            self.enhance_action.setChecked(False)

    def _on_enhance_toggled(self, on: bool) -> None:
        if on and self.image_source_action.isChecked():
            self.image_source_action.setChecked(False)

    def _on_enhance_source_loaded(self) -> None:
        """강화 원본을 불러왔다 — 그 그림의 생성 설정을 위젯에 그대로 얹는다.

        시드는 빼고 적용한다: 웹 UI도 강화할 때마다 새 시드를 쓰고(원본/1.5x/Max
        캡처의 시드가 전부 다르다), 고정 시드로 남으면 연속 생성이 막힌다.
        """
        settings = self.enhance_panel.metadata_settings
        if not self.enhance_panel.use_metadata or settings is None:
            return
        self.apply_reusable(dataclasses.replace(settings, seed=None))

    def _push_live_resolution(self) -> None:
        """배치 진행 중이면 해상도 변경을 다음 이미지부터 반영한다 (진행 중인 이미지는 그대로).

        i2i/인페인팅으로 잠겨 있으면 랜덤 후보를 만들지 않는다 (build_job과 동일한 규칙).
        해상도 랜덤 체크 상태도 함께 넘긴다 — 빠지면 배치 도중 체크를 켜고 꺼도 시작할 때의
        값이 계속 쓰인다.
        """
        if not self._service.is_running:
            return
        size = self.target_size()
        choices = () if self.locked_size() is not None else self.resolution_panel.random_resolution_choices()
        randomize = self.resolution_panel.random_resolution_enabled() and len(choices) >= 2
        self._service.set_live_resolution(size[0], size[1], choices, randomize)

    def _push_live_prompt(self) -> None:
        """배치 진행 중이면 프롬프트/캐릭터 프롬프트 변경을 다음 이미지부터 반영한다.

        진행 중인 이미지에는 영향이 없다 (`build_job`과 같은 조합 규칙을 그대로 따른다).
        """
        if not self._service.is_running:
            return
        spec = self.current_spec()
        uc_key = self.uc_preset_combo.currentData() or "none"
        prompt = spec.compose_prompt(self.prompt_edit.toPlainText(), quality=self.quality_check.isChecked())
        negative = spec.compose_negative(uc_key, self.negative_edit.toPlainText())
        plan = self.enhance_panel.plan()
        if plan is not None and self.enhance_panel.image_bytes is not None:
            prompt += plan.prompt_suffix  # build_job과 같은 조합 규칙을 유지한다
        self._service.set_live_prompt(
            prompt, negative, self.character_prompts.captions(), self.character_prompts.use_coords()
        )

    def _on_model_changed(self) -> None:
        spec = self.current_spec()
        # 콤보를 다시 채우기 전에 사용자 값을 잡아 둔다 — 절약 모드 콤보에는 Euler Ancestral만
        # 있어서, 채운 뒤에 읽으면 고르던 샘플러를 잃는다.
        previous = self._lockable_values()
        defaults = spec.defaults
        for combo, values, key in (
            (self.sampler_combo, spec.samplers, "sampler"),
            (self.scheduler_combo, spec.schedulers, "scheduler"),
        ):
            current = combo.currentText()
            combo.clear()
            combo.addItems(list(values))
            # 모델을 바꿔도 고르던 값은 유지하고, 새 모델에 없을 때만 기본값을 쓴다
            combo.setCurrentText(current if current in values else str(defaults.get(key, "")))
        self._rebuild_resolution_catalog()
        # 모델을 바꿔도 고른 UC 프리셋은 유지한다 (새 모델에 같은 키가 있을 때)
        previous_uc = self.uc_preset_combo.currentData()
        self.uc_preset_combo.clear()
        for preset_key in spec.uc_presets:
            self.uc_preset_combo.addItem(preset_key, userData=preset_key)
        previous_index = self.uc_preset_combo.findData(previous_uc)
        if previous_index >= 0:
            self.uc_preset_combo.setCurrentIndex(previous_index)
        # 모델이 지원하지 않는 기능은 UI가 선제적으로 막는다 (엔진 검증은 최후 방어선)
        self.character_prompts.setEnabled("characters" in spec.supports)
        supports_i2i = "img2img" in spec.supports
        self.image_source.setEnabled(supports_i2i)
        self.image_source_action.setEnabled(supports_i2i)
        if not supports_i2i:
            self.image_source_action.setChecked(False)
        self.image_source.draw_mask_button.setEnabled(
            "inpaint" in spec.supports and self.image_source.image_bytes is not None
        )
        self.enhance_panel.setEnabled(supports_i2i)
        self.enhance_action.setEnabled(supports_i2i)
        if not supports_i2i:
            self.enhance_action.setChecked(False)
        # Precise Reference — 미지원 모델에서는 들고 있는 레퍼런스를 요청에 넣지 않는다 (패널이 안내)
        self.precise_reference.set_supported("char_ref" in spec.supports)
        # 스텝·Prompt Guidance·Rescale은 모델을 바꿔도 사용자 값을 유지한다 (V5 모델들은 기본값이
        # 같다). 예전에는 매번 기본값(28 / 5.0)으로 되돌려, 절약 모드를 다녀오면 값을 잃었다.
        self._lock_fixed_settings(previous)

    def _lockable_values(self) -> dict[str, object]:
        """고정 대상 위젯의 현재 값."""
        return {
            "steps": self.steps_spin.value(),
            "sampler": self.sampler_combo.currentText(),
            "cfg_rescale": self.rescale_spin.value(),
            "uc_preset": self.uc_preset_combo.currentData(),
        }

    def _set_lockable_value(self, name: str, value: object) -> None:
        if name == "steps":
            self.steps_spin.setValue(int(value))
        elif name == "sampler":
            self.sampler_combo.setCurrentText(str(value))
        elif name == "cfg_rescale":
            self.rescale_spin.setValue(float(value))
        elif name == "uc_preset":
            index = self.uc_preset_combo.findData(value)
            if index >= 0:
                self.uc_preset_combo.setCurrentIndex(index)

    def _lock_fixed_settings(self, previous: dict[str, object] | None = None) -> None:
        """모델이 고정한 값(Medium Effort: 스텝·샘플러·Rescale·네거티브)을 위젯에 반영하고 잠근다.

        고정에 들어가기 전 사용자 값은 `_before_lock`에 기억했다가, 고정이 풀리면(다른 모델로
        돌아가면) 되돌린다. `previous`는 모델 변경 직전의 값이다 — 콤보를 다시 채우기 전에
        읽어 둬야 사라진 선택지(샘플러)도 기억할 수 있다. 고정 중에 다른 값이 들어오면
        (설정·프리셋·메타데이터 불러오기) 그 값을 새로 기억한다.

        값을 덮어쓴 다른 경로 뒤에도 다시 불러 화면이 실제 전송값과 어긋나지 않게 한다.
        네거티브 입력란은 지우지 않고 읽기 전용으로만 둔다. 전송값의 최종 강제는
        `ModelSpec.apply_fixed`가 한다.
        """
        spec = self.current_spec()
        tr = self._i18n.get_text
        fixed = spec.fixed_params
        fixed_values: dict[str, object | None] = {
            "steps": fixed.get("steps"),
            "sampler": fixed.get("sampler"),
            "cfg_rescale": None if spec.supports_cfg_rescale else 0.0,
            "uc_preset": spec.fixed_uc_preset,
        }
        current = self._lockable_values()
        for name, fixed_value in fixed_values.items():
            if fixed_value is not None:
                if name not in self._before_lock:
                    source = previous if previous is not None else current
                    self._before_lock[name] = source[name]
                elif current[name] != fixed_value:
                    self._before_lock[name] = current[name]
                self._set_lockable_value(name, fixed_value)
            elif name in self._before_lock:
                self._set_lockable_value(name, self._before_lock.pop(name))

        fixed_tip = tr("ui.fixed_by_model")
        for widget, name in (
            (self.steps_spin, "steps"),
            (self.sampler_combo, "sampler"),
            (self.rescale_spin, "cfg_rescale"),
            (self.uc_preset_combo, "uc_preset"),
        ):
            locked = fixed_values[name] is not None
            widget.setEnabled(not locked)
            widget.setToolTip(fixed_tip if locked else "")
        uc_locked = spec.fixed_uc_preset is not None
        uc_tip = tr("ui.negative_ignored_by_model") if uc_locked else ""
        for edit in [self.negative_edit, *(slot.uc_edit for slot in self.character_prompts.slots)]:
            edit.setReadOnly(uc_locked)
            edit.setToolTip(uc_tip)

    def _user_value(self, name: str) -> object:
        """저장할 값 — 고정 중이면 화면의 고정값이 아니라 고정 전 사용자 값."""
        if name in self._before_lock:
            return self._before_lock[name]
        return self._lockable_values()[name]

    # ── 설정 적용/수집 ────────────────────────────────────

    def _apply_settings(self) -> None:
        g = self._settings.generation
        idx = self.model_combo.findData(g.model)
        self.model_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._on_model_changed()
        self._select_resolution(g.width, g.height, g.resolution_group)
        if g.sampler in self.current_spec().samplers:
            self.sampler_combo.setCurrentText(g.sampler)
        self.steps_spin.setValue(g.steps)
        self.cfg_spin.setValue(g.cfg_scale)
        self.rescale_spin.setValue(g.cfg_rescale)
        self.quality_check.setChecked(g.quality_tags)
        uc_idx = self.uc_preset_combo.findData(g.uc_preset)
        if uc_idx >= 0:
            self.uc_preset_combo.setCurrentIndex(uc_idx)
        # 절약 모드로 종료했다면 위젯에는 고정값이 들어가므로, 저장된 사용자 값을 직접 기억시킨다
        # (샘플러는 절약 모드 콤보에 없어 위젯을 거칠 수 없다)
        saved = {
            "steps": g.steps,
            "sampler": g.sampler,
            "cfg_rescale": g.cfg_rescale,
            "uc_preset": g.uc_preset,
        }
        for name in self._before_lock:
            self._before_lock[name] = saved[name]
        # 시드는 시작할 때 항상 랜덤. 고정 시드는 의도적으로 켜는 일회성 상태다
        # (연속 생성에서 같은 그림만 반복되는 사고를 막는다).
        self.seed_random_check.setChecked(True)
        if g.seed >= 0:
            self.seed_edit.setText(str(g.seed))
        self.count_spin.setValue(self._settings.batch.count)
        self.delay_spin.setValue(self._settings.batch.delay_seconds)
        self.resolution_panel.set_random_resolution(self._settings.batch.random_resolution)
        self.resolution_panel.set_random_pair(
            self._settings.batch.random_resolution_pair, self._settings.batch.random_resolution_aspects
        )
        self._refresh_quick_buttons()
        self.image_source_action.setChecked(
            self._settings.show_image_source and self.image_source_action.isEnabled()
        )
        self.enhance_action.setChecked(self._settings.show_enhance and self.enhance_action.isEnabled())
        self.precise_reference_action.setChecked(self._settings.show_precise_reference)
        self.result_overlay_action.setChecked(self._settings.show_result_overlay)
        self.result_history_action.setChecked(self._settings.show_result_history)
        self.measure_credit_action.setChecked(self._settings.measure_credit)
        self._apply_shortcuts()
        self._apply_prompts()
        self._lock_fixed_settings()
        self._apply_prompt_font()
        self._sync_position_aspect()
        self._apply_section_states()  # Req 12.2
        self._refresh_section_summaries()  # Req 11.6, 11.8

    def _apply_prompt_font(self) -> None:
        """설정된 폰트 크기·색상을 프롬프트·네거티브·캐릭터 프롬프트 입력란에 적용한다.

        크기 0 / 색상 ""이면 해당 속성을 스타일시트에서 뺀다 — 테마 기본값이 그대로 보인다.
        강조(`2::text::`)/약화(`-2::text::`) 색은 위젯 스타일시트가 아니라 각 `PromptTabs`가
        들고 있는 `PromptHighlighter`에 적용한다 (V4의 high_emphasis_color/low_emphasis_color).
        """
        f = self._settings.prompt_font
        parts = []
        if f.size > 0:
            parts.append(f"font-size: {f.size}pt;")
        if f.color:
            parts.append(f"color: {f.color};")
        qss = " ".join(parts)
        edits = [self.prompt_edit, self.negative_edit]
        for slot in self.character_prompts.slots:
            edits.extend((slot.prompt_edit, slot.uc_edit))
        for edit in edits:
            edit.setStyleSheet(qss)

        high_color = QColor(f.emphasis_color) if f.emphasis_color else None
        low_color = QColor(f.deemphasis_color) if f.deemphasis_color else None
        self.prompt_tabs.set_emphasis_colors(high_color, low_color)
        for slot in self.character_prompts.slots:
            slot.tabs.set_emphasis_colors(high_color, low_color)

    def _apply_prompts(self) -> None:
        """마지막 세션의 프롬프트 복원."""
        p = self._settings.prompts
        self.prompt_edit.setPlainText(p.prompt)
        self.negative_edit.setPlainText(p.negative_prompt)
        if p.characters:
            self.character_prompts.load_captions(
                tuple(
                    CharacterCaption(prompt=c.prompt, uc=c.uc, center_x=c.center_x, center_y=c.center_y)
                    for c in p.characters
                )
            )
        self.character_prompts.set_use_coords(p.use_coords)
        self.character_prompts.set_manual_position_override(p.manual_position_override)

    def collect_settings(self) -> AppSettings:
        """현재 위젯 상태를 설정 객체로 (종료 시 영속화용)."""
        self._save_splitters()
        self._save_window_geometry()
        # 이 메서드는 이벤트 루프가 끝난 뒤에 불린다 — Qt가 주기적으로 돌려 주는
        # 자동 flush를 더는 기대할 수 없으므로 여기서 직접 내려쓴다.
        self._qsettings.sync()
        s = self._settings
        g = s.generation
        g.model = self.model_combo.currentData()
        g.width, g.height = self.resolution_panel.size()
        selected_group = self.resolution_panel.current_group()
        g.resolution_group = selected_group.value if selected_group is not None else ""
        g.sampler = str(self._user_value("sampler"))
        g.scheduler = self.scheduler_combo.currentText()
        g.steps = int(self._user_value("steps"))
        g.cfg_scale = self.cfg_spin.value()
        g.cfg_rescale = float(self._user_value("cfg_rescale"))
        g.quality_tags = self.quality_check.isChecked()
        g.uc_preset = str(self._user_value("uc_preset") or "heavy")
        g.seed = -1 if self.seed_random_check.isChecked() else self._seed_value()
        s.batch.count = self.count_spin.value()
        s.batch.delay_seconds = self.delay_spin.value()
        s.batch.random_resolution = self.resolution_panel.random_resolution_enabled()
        s.batch.random_resolution_pair = self.resolution_panel.random_pair_enabled()
        s.batch.random_resolution_aspects = [a.value for a in self.resolution_panel.random_pair_aspects()]
        s.show_image_source = self.image_source_action.isChecked()
        s.show_enhance = self.enhance_action.isChecked()
        s.show_precise_reference = self.precise_reference_action.isChecked()
        s.show_result_overlay = self.result_overlay_action.isChecked()
        s.show_result_history = self.result_history_action.isChecked()
        s.measure_credit = self.measure_credit_action.isChecked()
        p = s.prompts
        p.prompt = self.prompt_edit.toPlainText()
        p.negative_prompt = self.negative_edit.toPlainText()
        p.use_coords = self.character_prompts.use_coords()
        p.manual_position_override = self.character_prompts.manual_position_override()
        p.characters = [
            CharacterPromptState(prompt=c.prompt, uc=c.uc, center_x=c.center_x, center_y=c.center_y)
            for c in self.character_prompts.captions()
        ]
        return s

    def _refresh_quick_buttons(self) -> None:
        """설정의 퀵 매수 값으로 버튼 문구를 다시 만든다 (옵션 저장·언어 전환 후)."""
        tr = self._i18n.get_text
        counts = self._settings.batch.quick_counts
        hint = tr("generate_dialog.preset_group")
        for index, button in enumerate(self.quick_buttons):
            has_value = index < len(counts)
            button.setText(tr("generate_dialog.count_n", counts[index]) if has_value else "")
            button.setToolTip(hint if has_value else "")
            button.setVisible(has_value)
            button.setEnabled(has_value and not self._is_running and self._logged_in)

    def _apply_shortcuts(self) -> None:
        """설정의 생성 단축키를 액션에 건다 (빈 값이면 단축키 없음)."""
        shortcuts = self._settings.shortcuts
        for action, value in (
            (self.generate_once_action, shortcuts.generate_once),
            (self.generate_auto_action, shortcuts.generate_auto),
            (self.stop_action, shortcuts.stop),
        ):
            action.setShortcut(QKeySequence(value))
        self._refresh_shortcut_tooltips()

    def _refresh_shortcut_tooltips(self) -> None:
        """버튼에 마우스를 올리면 단축키가 보이게 한다."""
        for button, action in (
            (self.once_button, self.generate_once_action),
            (self.auto_button, self.generate_auto_action),
            (self.stop_button, self.stop_action),
        ):
            button.setToolTip(action.shortcut().toString(QKeySequence.SequenceFormat.NativeText))

    @staticmethod
    def _click_if_enabled(button: QPushButton) -> None:
        if button.isEnabled():
            button.click()

    def _refresh_cost_estimate(self) -> None:
        """생성 바의 예상 소모량 문구 — 지금 해상도·스텝·매수 기준.

        숫자는 `도구 → V5 크레딧 소모량 측정`을 켜고 돌린 배치에서만 나온다. 측정한 적 없는
        해상도·스텝이면 추정하지 않고 "측정값 없음"으로 둔다 (공식을 지어내지 않는다).
        """
        tr = self._i18n.get_text
        count = self.count_spin.value()
        estimate = self._credit_estimator.estimate_cost(self.target_size(), self.steps_spin.value(), count)
        if estimate is None:
            self.cost_label.setText(tr("generate.cost_unknown"))
            self.cost_label.setToolTip(tr("generate.cost_unknown_hint"))
            return
        estimate = with_extra_anlas(
            estimate, len(self.precise_reference.references()) * ANLAS_PER_REFERENCE, count
        )
        per_image, total = format_estimate(estimate)
        if total:
            self.cost_label.setText(tr("generate.cost_with_total", per_image, count, total))
        else:
            self.cost_label.setText(tr("generate.cost_per_image", per_image))
        self.cost_label.setToolTip(tr("generate.cost_hint"))

    def _seed_value(self) -> int:
        try:
            return max(0, int(self.seed_edit.text().strip() or "0"))
        except ValueError:
            return 0

    # ── 옵션 ─────────────────────────────────────────────

    def open_options(self) -> OptionsDialog:
        """옵션 다이얼로그를 모달로 연다 (Req 1.1).

        다이얼로그는 드래프트 사본을 편집하므로, 저장에 성공했을 때만 `applied`가 오고
        그때 `_on_options_applied()`가 화면을 맞춘다. 취소는 아무것도 하지 않는다.
        """
        dialog = OptionsDialog(
            self._i18n,
            self._settings,
            supports_i2i="img2img" in self.current_spec().supports,
            parent=self,
        )
        dialog.applied.connect(self._on_options_applied)
        dialog.exec()
        if dialog.result() == QDialog.DialogCode.Accepted:
            # 안내는 다이얼로그가 닫힌 뒤에 — 저장 중에 모달을 겹쳐 띄우지 않는다 (Req 2.6).
            self._show_option_notices(dialog.notices())
        return dialog

    def _on_options_applied(self) -> None:
        """저장된 옵션을 메인 윈도우 위젯·메뉴·컴포넌트에 반영한다."""
        s = self._settings
        self.count_spin.setValue(s.batch.count)  # Req 4.2
        self.delay_spin.setValue(s.batch.delay_seconds)
        self._refresh_quick_buttons()
        self.image_source_action.setChecked(  # Req 6.3 (토글이 패널 표시까지 맞춘다)
            s.show_image_source and self.image_source_action.isEnabled()
        )
        self.enhance_action.setChecked(s.show_enhance and self.enhance_action.isEnabled())
        self.precise_reference_action.setChecked(s.show_precise_reference)
        self.result_overlay_action.setChecked(s.show_result_overlay)
        self.measure_credit_action.setChecked(s.measure_credit)  # Req 8.8
        self._refresh_tag_completer()  # Req 7.3
        self._apply_prompt_font()
        ensure_dirs(s)  # 새로 지정한 폴더를 미리 만들어 둔다
        self._preset_store = PresetStore(Path(s.presets_dir))  # Req 2.5
        self._service.reload_artist_combos(s.artist_combos_dir)
        if self._artist_combo_dialog is not None:
            self._artist_combo_dialog.set_directory(s.artist_combos_dir)
        self._apply_shortcuts()
        self._rebuild_resolution_catalog()  # Req 5.9, 5.10
        self._apply_section_states()  # Req 6.4 (섹션 접힘 상태 초기화)
        self._refresh_section_summaries()

    # ── 접이식 섹션 (요약 / 접힘 상태) ──────────────────────

    def _wire_sections(self) -> None:
        """본문 값 변경 → 요약 갱신, 접힘 상태 변경 → 설정 반영 (Req 11.8, 12.1)."""
        for signal in (
            self.steps_spin.valueChanged,
            self.cfg_spin.valueChanged,
            self.rescale_spin.valueChanged,
            self.sampler_combo.currentTextChanged,
            self.seed_random_check.toggled,
            self.seed_edit.textChanged,
            self.uc_preset_combo.currentTextChanged,
            self.quality_check.toggled,
        ):
            signal.connect(self._refresh_section_summaries)
        self.ai_section.toggled.connect(lambda on: self._on_section_toggled("ai_settings_expanded", on))
        self.character_prompts.position_section.toggled.connect(
            lambda on: self._on_section_toggled("position_panel_expanded", on)
        )

    def _compose_ai_summary(self) -> str:
        """접힌 `AI 설정` 섹션에 보일 한 줄 요약 (Req 11.6)."""
        tr = self._i18n.get_text
        seed_label = (
            tr("image_options.random") if self.seed_random_check.isChecked() else str(self._seed_value())
        )
        return compose_ai_summary(
            steps=self.steps_spin.value(),
            cfg_scale=self.cfg_spin.value(),
            seed_label=seed_label,
            sampler=self.sampler_combo.currentText(),
            template=tr("ui.summary_ai"),
        )

    def _refresh_section_summaries(self) -> None:
        """`AI 설정` 요약을 현재 값으로 다시 만든다 (접힘 여부와 무관, Req 11.8)."""
        self.ai_section.refresh_summary()

    def _on_section_toggled(self, field: str, expanded: bool) -> None:
        """섹션 접힘 상태를 `settings.ui`에 반영한다 (Req 12.1)."""
        setattr(self._settings.ui, field, expanded)

    def _apply_section_states(self) -> None:
        """`settings.ui`에 저장된 펼침 상태·섹션 배치를 적용한다 (Req 12.2)."""
        ui = self._settings.ui
        self.ai_section.set_expanded(ui.ai_settings_expanded)
        self.character_prompts.set_position_panel_expanded(ui.position_panel_expanded)
        self.section_list.set_order(ui.section_order)
        self.generate_dock.set_edge(ui.generate_bar_position)
        self.lock_sections_action.setChecked(ui.sections_locked)
        self._on_lock_sections_toggled(ui.sections_locked)

    # ── 섹션 배치 (순서 / 생성 바 자리 / 잠금) ─────────────────

    def _on_section_order_changed(self, order: list[str]) -> None:
        self._settings.ui.section_order = list(order)

    def _on_generate_edge_changed(self, edge: str) -> None:
        self._settings.ui.generate_bar_position = edge

    def _on_lock_sections_toggled(self, locked: bool) -> None:
        self.section_list.set_locked(locked)
        self.generate_dock.set_locked(locked)
        self._settings.ui.sections_locked = locked

    def _show_option_notices(self, keys: tuple[str, ...]) -> None:
        """옵션 페이지가 낸 안내 문구를 한 번에 보여 준다 (Req 2.6)."""
        if not keys:
            return
        tr = self._i18n.get_text
        QMessageBox.information(self, tr("options.title"), "\n".join(tr(key) for key in keys))

    # ── 로그 ─────────────────────────────────────────────

    def open_logs(self) -> LogDialog:
        """로그 뷰어. 닫을 때 디버그 로그 설정을 즉시 반영한다."""
        directory = self._settings.log_dir_path()
        dialog = LogDialog(
            self._i18n,
            log_path(directory),
            crash_log_path(directory),
            debug_enabled=self._settings.debug_logging,
            parent=self,
        )
        dialog.exec()
        if dialog.debug_enabled != self._settings.debug_logging:
            self._settings.debug_logging = dialog.debug_enabled
            configure_logging(directory, debug=dialog.debug_enabled)
            logger.info("debug logging %s", "enabled" if dialog.debug_enabled else "disabled")
        return dialog

    # ── 이미지 정보 (드래그&드롭 / 메뉴) ────────────────────

    # ── 로그인 / 로그아웃 (V4식) ──────────────────────────

    def _validate_token(self, token: str) -> None:
        """토큰으로 로그인하고 실제 API를 한 번 호출해 유효성을 확인한다.

        `login_with_token`은 형식만 보므로, 실제 호출이 실패하면 세션에 못 쓰는 토큰이
        남는다. 그 상태로 두면 `is_logged_in`이 참이 되어 로그인된 것처럼 보인다 —
        실패하면 반드시 되돌린다. `app.main()`의 시작 시 자동 로그인도 같은 절차를 쓴다.
        """
        session = self._client.session
        session.login_with_token(token)
        try:
            self._client.get_anlas()
        except Exception:
            session.logout()
            raise

    def _on_open_login(self) -> None:
        """파일 → 로그인. 로그인 상태면 로그아웃 창을, 아니면 토큰 입력 창을 띄운다."""
        session = self._client.session
        dialog = LoginDialog(
            self._i18n,
            self._validate_token,
            parent=self,
            logged_in=session.is_logged_in,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        if dialog.logout_requested:
            self._logout()
            return

        # 로그인 성공 (다이얼로그가 이미 검증했다)
        if dialog.remember:
            credentials.save_credential(credentials.TOKEN_KEY, dialog.token)
        else:
            credentials.delete_credential(credentials.TOKEN_KEY)
        self.set_logged_in(True)

    def _logout(self) -> None:
        """세션과 저장된 토큰을 함께 지운다 — 다음 실행 때 다시 물어본다."""
        tr = self._i18n.get_text
        self._client.session.logout()
        credentials.delete_credential(credentials.TOKEN_KEY)
        self.set_logged_in(False)
        QMessageBox.information(self, tr("dialogs.logout_complete_title"), tr("dialogs.logout_complete"))

    # ── API 계정 전환 (여러 계정을 번갈아 쓰는 사용자용) ──────

    def _on_open_accounts(self) -> None:
        """파일 → API 계정 관리. 저장해 둔 토큰 중 하나로 즉시 갈아탄다."""
        dialog = AccountsDialog(
            self._i18n,
            self._switch_account,
            current_token=self._client.session.access_token or "",
            parent=self,
        )
        dialog.exec()
        if dialog.switched:
            self.set_logged_in(self._client.session.is_logged_in)

    def _switch_account(self, token: str) -> None:
        """새 토큰으로 로그인해 본다. 실패하면 쓰던 계정을 그대로 되돌린다.

        `_validate_token`은 실패할 때 세션을 비우므로, 되돌리지 않으면 멀쩡히 쓰던
        계정까지 로그아웃된 것처럼 보인다. 진행 중인 연속 생성은 건드리지 않는다 —
        다음 요청부터 새 토큰이 쓰인다.
        """
        previous = self._client.session.access_token
        try:
            self._validate_token(token)
        except Exception:
            if previous and accounts.is_valid_token(previous):
                self._client.session.login_with_token(previous)
            raise
        logger.info("switched to another API account")

    def set_logged_in(self, logged_in: bool) -> None:
        """로그인 상태를 반영한다 — 생성 버튼, 상태바, 잔액 표시.

        창을 띄운 쪽(`app.main()`)도 시작 직후 이걸 한 번 부른다.
        """
        tr = self._i18n.get_text
        self._logged_in = logged_in
        self._refresh_generate_buttons()
        self.login_label.setText(tr("statusbar.logged_in") if logged_in else tr("statusbar.before_login"))
        if logged_in:
            self.refresh_anlas()
        else:
            # 남은 잔액 표시가 로그아웃 후에도 떠 있으면 오해를 준다
            self.anlas_label.clear()
            self._show_usage(None)
            self._credit_gauge.setVisible(False)
            self.status_label.setText(tr("statusbar.before_login"))

    def _on_open_image_info(self) -> None:
        """메뉴에서 연다 — 파일 선택 창을 먼저 띄우지 않는다.

        V4와 같은 흐름이다: 창부터 뜨고, 그 안에서 파일 열기 버튼을 누르거나
        이미지를 끌어다 놓는다. 창은 모드리스라 메인 창을 막지 않는다.
        """
        self._show_image_info()

    def open_image_info(self, path: str) -> ImageInfoDialog:
        """PNG의 생성 정보를 보여주고, 사용자가 수락하면 설정을 UI에 적용한다."""
        from pathlib import Path as _Path

        dialog = self._show_image_info()
        dialog.load_file(_Path(path))
        return dialog

    def _show_image_info(self) -> ImageInfoDialog:
        """이미지 정보 창을 띄우고 돌려준다 (없으면 만들고, 있으면 앞으로 가져온다)."""
        if self._image_info_dialog is None:
            self._image_info_dialog = ImageInfoDialog(self._i18n, self)
            self._image_info_dialog.settings_selected.connect(self.apply_reusable)
        dialog = self._image_info_dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def apply_reusable(self, s: ReusableSettings) -> None:
        """메타데이터에서 복원한 값만 위젯에 반영한다 (None인 필드는 현재 값 유지)."""
        if s.model is not None:
            # 모델을 먼저 바꾼다 — 모델 변경이 스텝·샘플러를 기본값으로 되돌리므로 아래 값이 그 위에 얹힌다
            index = self.model_combo.findData(s.model)
            if index >= 0:
                self.model_combo.setCurrentIndex(index)
        if s.prompt is not None:
            self.prompt_edit.setPlainText(s.prompt)
        if s.negative_prompt is not None:
            # 프리셋 텍스트가 앞에 붙어 있으므로, 재사용 시에는 프리셋을 끄고 원문 그대로 쓴다
            none_index = self.uc_preset_combo.findData("none")
            if none_index >= 0:
                self.uc_preset_combo.setCurrentIndex(none_index)
            self.negative_edit.setPlainText(s.negative_prompt)
            self.quality_check.setChecked(False)  # 프롬프트에 이미 포함되어 있음
        if s.seed is not None:
            self.seed_random_check.setChecked(False)
            self.seed_edit.setText(str(s.seed))
        if s.steps is not None:
            self.steps_spin.setValue(s.steps)
        if s.cfg_scale is not None:
            self.cfg_spin.setValue(s.cfg_scale)
        if s.cfg_rescale is not None:
            self.rescale_spin.setValue(s.cfg_rescale)
        if s.sampler is not None:
            index = self.sampler_combo.findText(s.sampler)
            if index >= 0:
                self.sampler_combo.setCurrentIndex(index)
        if s.scheduler is not None:
            index = self.scheduler_combo.findText(s.scheduler)
            if index >= 0:
                self.scheduler_combo.setCurrentIndex(index)
        if s.width and s.height:
            self._select_resolution(s.width, s.height)
        if s.characters:
            self.character_prompts.load_captions(s.characters)
        self._lock_fixed_settings()
        self.status_label.setText(self._i18n.get_text("image_info.applied"))

    # ── 창 닫기 ──────────────────────────────────────────

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 콜백 이름)
        """메인 창을 닫으면 곁창(어시스턴트·갤러리·이미지 정보)도 함께 닫는다.

        모두 모드리스라 그냥 두면 메인 창이 사라져도 남아 있고, 창이 하나라도 열려 있는
        동안은 `app.exec()`이 돌아오지 않아 앱이 끝나지 않는다 (설정 저장도 그 뒤다).
        """
        for window in (
            self._assistant_dialog,
            self._gallery_view,
            self._image_info_dialog,
            self._scene_queue_dialog,
            self._artist_combo_dialog,
        ):
            if window is not None:
                window.close()
        self._tag_knowledge.shutdown()
        super().closeEvent(event)

    # ── 드래그&드롭 ─────────────────────────────────────

    def dragEnterEvent(self, event) -> None:  # noqa: N802 (Qt 콜백 이름)
        if self._dropped_image(event) is not None:
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 (Qt 콜백 이름)
        path = self._dropped_image(event)
        if path is not None:
            event.acceptProposedAction()
            self.open_image_info(path)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt 콜백 이름)
        """메인 창 안 어디에 이미지를 놓아도 이미지 정보를 연다 (i2i·강화 패널은 예외).

        기본 QLineEdit·QComboBox·QPlainTextEdit는 파일 URL을 받으면 경로 문자열을
        그대로 삽입한다 — "정해진 자리"(프롬프트·캐릭터 슬롯)를 벗어나 시드칸·파일명칸
        같은 입력 위젯에 놓으면 텍스트가 붙어 버렸다. 여기서 이미지 드롭을 먼저 가로채
        `open_image_info`로 보내고, 이미지가 아닌 드롭(일반 텍스트)은 원래대로 흘려보낸다.

        i2i·강화 패널 위(안의 입력칸 포함)에 놓은 이미지는 정보를 여는 대신 그 패널의
        원본으로 불러온다 — `이미지 선택...`으로 고른 것과 같다.

        메인 창 위젯 트리에 속한 대상만 다룬다 — 별도 창인 아레나 다이얼로그는 드롭을
        작가 명단으로 쓰는 등 제 나름의 처리를 갖고 있어 건드리면 안 된다.
        """
        if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            if self._is_own_widget(obj):
                panel = self._source_panel_at(obj)
                if panel is None:
                    path = self._dropped_image(event)
                else:
                    path = self._dropped_image(event, SUPPORTED_SUFFIXES)
                if path is not None:
                    event.acceptProposedAction()
                    if event.type() == QEvent.Type.Drop:
                        if panel is None:
                            self.open_image_info(path)
                        else:
                            panel.load_image(path)
                    return True
        return super().eventFilter(obj, event)

    def _source_panel_at(self, widget: QWidget) -> ImageSourceWidget | EnhancePanel | None:
        """`widget`이 속한 원본 이미지 패널(i2i·강화). 그 밖의 자리면 None."""
        for panel in (self.image_source, self.enhance_panel):
            if widget is panel or panel.isAncestorOf(widget):
                return panel
        return None

    def _is_own_widget(self, obj: QObject) -> bool:
        """`obj`가 이 메인 창 자체의 위젯인지 — 별개의 최상위 창은 제외한다.

        아레나 다이얼로그·이미지 정보 창은 부모가 메인 창이지만 **별개의 최상위 창**이라
        `parentWidget()` 체인은 메인 창까지 이어진다. 그래서 부모 체인으로 판별하면
        아레나에 놓은 드롭(작가만 읽는다)까지 이 필터가 가로채 버렸다. `window()`는
        위젯이 실제로 속한 최상위 창을 돌려주므로, 그게 메인 창일 때만 손댄다.
        """
        widget = obj if isinstance(obj, QWidget) else None
        return widget is not None and widget.window() is self

    @staticmethod
    def _dropped_image(event, suffixes: tuple[str, ...] = (".png", ".webp")) -> str | None:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return None
        for url in mime.urls():
            local = url.toLocalFile()
            if local and Path(local).suffix.lower() in suffixes:
                return local
        return None

    # ── 잡 빌드/실행 ─────────────────────────────────────

    def build_job(self, count: int, *, enhance: bool = True) -> GenerationJob:
        """위젯 상태를 불변 잡으로 스냅숏. 여기 이후 워커는 위젯을 안 본다.

        `enhance=False`는 폴더 강화용이다 — 거기서는 패널이 들고 있는 한 장이 아니라
        대기열의 각 이미지로 요청을 만들므로, 기본 요청에 강화를 미리 얹으면 안 된다
        (프롬프트 꼬리가 두 번 붙는다).
        """
        spec = self.current_spec()
        uc_key = self.uc_preset_combo.currentData() or "none"
        prompt = spec.compose_prompt(self.prompt_edit.toPlainText(), quality=self.quality_check.isChecked())
        negative = spec.compose_negative(uc_key, self.negative_edit.toPlainText())

        # i2i/인페인팅은 원본 이미지 크기를 그대로 쓴다 (스모크로 검증된 동작)
        size = self.target_size()
        randomize = self.seed_random_check.isChecked()
        # i2i/인페인팅으로 해상도가 잠겨 있으면 랜덤 해상도는 원본 크기를 덮어쓰면 안 되므로 끈다.
        resolution_choices = (
            self.resolution_panel.random_resolution_choices() if self.locked_size() is None else ()
        )
        randomize_resolution = (
            self.resolution_panel.random_resolution_enabled() and len(resolution_choices) >= 2
        )
        request = GenerationRequest(
            action=self.image_source.action(),
            prompt=prompt,
            negative_prompt=negative,
            width=size[0],
            height=size[1],
            seed=0 if randomize else self._seed_value(),
            steps=self.steps_spin.value(),
            cfg_scale=self.cfg_spin.value(),
            cfg_rescale=self.rescale_spin.value(),
            sampler=self.sampler_combo.currentText(),
            scheduler=self.scheduler_combo.currentText(),
            model=spec.key,
            uc_preset_id=uc_key,
            # 품질 태그를 프롬프트에 붙이지 않으면 프리셋 식별자도 none이다 (웹 UI와 동일:
            # 강화 요청 캡처는 qualityPresetId="none" / tag_hint_qt=0 이었다).
            quality_preset_id="standard" if self.quality_check.isChecked() else "none",
            characters=self.character_prompts.captions(),
            use_coords=self.character_prompts.use_coords(),
            image=self.image_source.image_bytes,
            mask=self.image_source.mask_bytes,
            strength=self.image_source.strength,
            noise=self.image_source.noise,
            add_original_image=self.image_source.add_original_image,
            character_refs=self.precise_reference.references(),
        )
        if enhance:
            request = self._with_enhance(request)
        return GenerationJob(
            request=request,
            count=count,
            delay_seconds=self.delay_spin.value(),
            save_dir=self._settings.save_dir,
            filename_template=self._settings.filename_template,
            image_format=self._settings.image_format,
            prompt_word_limit=self._settings.prompt_word_limit,  # Req 3.5
            character_word_limit=self._settings.character_word_limit,  # Req 3.6
            randomize_seed=randomize,
            measure_credit=self.measure_credit_action.isChecked(),
            randomize_resolution=randomize_resolution,
            resolution_choices=resolution_choices,
        )

    def _with_enhance(self, request: GenerationRequest) -> GenerationRequest:
        """강화 패널이 원본을 들고 있으면 t2i 요청을 강화(i2i) 요청으로 바꾼다.

        크기·프롬프트 꼬리·서버 업스케일 요청은 전부 `core/enhance.py`가 정한다.
        """
        plan = self.enhance_panel.plan()
        image = self.enhance_panel.image_bytes
        if plan is None or image is None:
            return request
        return apply_enhance(
            request,
            image=image,
            plan=plan,
            strength=self.enhance_panel.strength,
            noise=self.enhance_panel.noise,
        )

    def _on_enhance_folder(self) -> None:
        """폴더 대기열의 이미지를 한 장씩 강화한다 (V4.5의 벌크 강화).

        이미지마다 크기도 프롬프트도 다르므로 하나의 요청을 반복할 수 없다 —
        `GenerationJob.request_provider`로 장마다 요청을 새로 만든다.
        """
        tr = self._i18n.get_text
        sources = self.enhance_panel.sources
        if not sources:
            QMessageBox.information(self, tr("errors.warning"), tr("enhance.folder_none"))
            return

        # 시작 전에 거른다 — 배율을 못 쓰는 크기가 섞여 있으면 Anlas를 쓰다 중간에 멈춘다.
        amount = self.enhance_panel.amount
        blocked = unusable_sources(sources, amount)
        if blocked:
            QMessageBox.warning(
                self,
                tr("errors.warning"),
                tr("enhance.folder_blocked", len(blocked), len(sources), amount),
            )
            return

        job = self.build_job(count=len(sources), enhance=False)
        provider = build_enhance_provider(
            job.request,  # 패널이 들고 있는 한 장이 아니라 대기열의 각 이미지로 강화한다
            sources,
            amount=self.enhance_panel.amount,
            strength=self.enhance_panel.strength,
            noise=self.enhance_panel.noise,
            use_metadata=self.enhance_panel.use_metadata,
        )
        job = dataclasses.replace(
            job,
            request_provider=provider,
            randomize_resolution=False,
            resolution_choices=(),
        )
        self._start_job(job)

    def _on_generate_once(self) -> None:
        job = self._resolve_duplicate(self.build_job(count=1))
        if job is not None:
            self._start_job(job)

    def _on_generate_auto(self) -> None:
        self._start_auto(self.count_spin.value())

    def _on_quick_generate(self, index: int) -> None:
        """퀵 매수 버튼 — 그 매수를 입력란에 넣고 바로 연속 생성한다 (V4.5와 같은 동작).

        입력란까지 같이 바꾸는 이유: 지금 몇 장을 돌리는 중인지 화면에 남고, 종료할 때
        그 값이 설정에 저장되어 다음 실행에도 이어진다.
        """
        counts = self._settings.batch.quick_counts
        if not 0 <= index < len(counts):
            return  # 설정이 4칸을 채우지 못한 경우 — 버튼은 비활성 상태다
        count = counts[index]
        self.count_spin.setValue(count)
        self._start_auto(count)

    def _start_auto(self, count: int) -> None:
        """연속 생성 시작 — 매수 입력란과 퀵 버튼이 함께 쓰는 경로."""
        # 고정 시드로 연속 생성하면 같은 그림만 반복되고 Anlas만 나간다.
        if count != 1 and not self.seed_random_check.isChecked():
            tr = self._i18n.get_text
            QMessageBox.warning(self, tr("errors.title"), tr("errors.fixed_seed_batch"))
            self.status_label.setText(tr("errors.fixed_seed_batch"))
            return
        job = self._resolve_duplicate(self.build_job(count=count))
        if job is not None:
            self._start_job(job)

    def _resolve_duplicate(self, job: GenerationJob) -> GenerationJob | None:
        """직전에 완성한 이미지와 요청이 완전히 같으면 옵션대로 처리한다.

        메타데이터를 끌어다 놓으면 시드까지 그대로 복원되므로, 그 상태에서 생성을 두 번
        누르면 같은 이미지에 크레딧을 두 번 쓴다. `batch.duplicate_action`이
        "그대로 생성 / 시드 자동 랜덤(기본) / 경고 후 중단" 중 무엇을 할지 정한다.

        같은 요청이라도 결과가 달라지는 경우는 건드리지 않는다 — 시드 랜덤이 켜져 있거나
        (`job.randomize_seed`), 프롬프트에 와일드카드·랜덤 문법이 들어 있을 때.

        반환값은 시작할 잡 — None이면 생성하지 않는다.
        """
        action = duplicate_action(self._settings.batch.duplicate_action)
        if action == "generate" or job.randomize_seed:
            return job
        if job.request != self._last_completed_request:
            return job
        if _has_dynamic_prompt(job.request):
            return job

        tr = self._i18n.get_text
        if action == "block":
            QMessageBox.warning(self, tr("errors.title"), tr("errors.duplicate_generation"))
            self.status_label.setText(tr("errors.duplicate_generation"))
            return None
        # 시드는 서비스의 랜덤 시드와 같은 범위에서 뽑는다 (generation_service._prepare_request).
        seed = random.randint(1, 2**32 - 1)
        self.seed_edit.setText(str(seed))  # 화면에도 실제로 쓰인 시드가 남아야 한다
        self.status_label.setText(tr("statusbar.duplicate_seed_changed", seed))
        return dataclasses.replace(job, request=job.request.with_seed(seed))

    def _start_job(self, job: GenerationJob) -> None:
        try:
            self._service.start(job)
        except RuntimeError:
            return  # 이미 실행 중 — 버튼 비활성화가 정상이면 도달하지 않음
        self._running_request = job.request
        self._set_running(True)
        # 첫 ImageStarted가 오기 전에도 즉시 반응을 보여준다
        self.status_label.setText(self._i18n.get_text("statusbar.generating"))

    def _on_stop_clicked(self) -> None:
        """세팅별 연속 생성 중이면 이번 이미지를 끝으로 순환도 멈춘다 (V4와 동일)."""
        self._settings_batch.request_stop()
        self._scene_queue.request_stop()
        self._service.stop()

    # ── 세팅별 연속 생성 (V4의 "세팅별 연속 생성") ──────────────

    _SETTINGS_BATCH_MIN_FILES = 2

    def _on_generate_by_settings(self) -> None:
        """세팅 파일 2개 이상을 골라, 생성마다 다음 파일을 불러오며 순환 생성한다.

        총 매수는 `count_spin`을 그대로 쓴다 (0 = 무제한, 일반 연속 생성과 같은 규칙).
        각 세팅 파일로 만든 이미지는 `save_dir/<세팅 파일명>/`에 저장된다 (V4와 동일).
        """
        tr = self._i18n.get_text
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("errors.settings_load_caption"), self._settings.presets_dir, self._settings_file_filter()
        )
        if not paths:
            return
        if len(paths) < self._SETTINGS_BATCH_MIN_FILES:
            QMessageBox.information(self, tr("errors.warning"), tr("errors.settings_select_min_two"))
            return

        self._settings_batch.start(paths, self.count_spin.value())
        if not self._advance_settings_batch():
            self._settings_batch.reset()

    def _advance_settings_batch(self) -> bool:
        """다음 세팅 파일을 불러와 적용하고 그 파일로 이미지 1장을 생성한다.

        진행 중 이미지에는 영향이 없다 — 매 순환마다 새 `GenerationJob`(count=1)을
        만들어 시작한다. 성공하면 True, 파일을 읽지 못하거나 이미 실행 중이면 False.
        """
        tr = self._i18n.get_text
        self._settings_batch.next_index(randomize=self._settings.batch.random_settings_order)
        path = self._settings_batch.current_path()

        defaults = self._get_current_preset_config().model_dump()
        try:
            loaded = settings_file.load(Path(path), defaults=defaults)
        except PresetError as e:
            QMessageBox.warning(self, tr("errors.title"), self._preset_error_text(e))
            return False

        self._on_preset_loaded(loaded.preset)
        if loaded.seed is not None:
            self.seed_random_check.setChecked(False)
            self.seed_edit.setText(str(loaded.seed))

        stem = Path(path).stem
        job = self.build_job(count=1)
        job = dataclasses.replace(job, save_dir=str(Path(job.save_dir) / stem))
        try:
            self._service.start(job)
        except RuntimeError:
            return False
        self._set_running(True)
        batch = self._settings_batch
        if batch.total:
            self.status_label.setText(
                tr("statusbar.by_settings_progress", batch.completed + 1, batch.total, stem)
            )
        else:
            self.status_label.setText(tr("statusbar.by_settings_progress_inf", batch.completed + 1, stem))
        return True

    def _set_running(self, running: bool) -> None:
        self._is_running = running
        self._refresh_generate_buttons()

    def _refresh_generate_buttons(self) -> None:
        """생성 버튼 활성 조건은 두 가지다 — 실행 중이 아니고, 로그인되어 있을 것."""
        can_start = not self._is_running and self._logged_in
        self.once_button.setEnabled(can_start)
        self.auto_button.setEnabled(can_start)
        self.by_settings_button.setEnabled(can_start)
        self.enhance_panel.set_busy(not can_start)
        self.stop_button.setEnabled(self._is_running)
        self._refresh_quick_buttons()
        if self._scene_queue_dialog is not None:
            self._scene_queue_dialog.set_can_run(can_start)

    # ── 서비스 이벤트 (메인 스레드에서 수신) ──────────────

    def _on_generation_event(self, event: GenerationEvent) -> None:
        # 아레나가 뽑는 습작은 아레나 창이 처리한다 — 결과 미리보기·갤러리·진행
        # 표시에 끼어들면 안 된다.
        if self._arena is not None and self._arena.handle_event(event):
            return
        tr = self._i18n.get_text
        if isinstance(event, JobStarted):
            self._job_total = event.total
        elif isinstance(event, ImageStarted):
            if self._scene_queue.active:
                self.status_label.setText(self._scene_status(event.index, self._job_total or 0))
            elif self._job_total == 1:
                self.status_label.setText(tr("statusbar.generating"))
            elif self._job_total in (0, None):
                self.status_label.setText(tr("statusbar.auto_generating_inf"))
            else:
                self.status_label.setText(tr("statusbar.auto_generating_count", event.index, self._job_total))
        elif isinstance(event, WaitingNext):
            self.status_label.setText(tr("statusbar.auto_wait", _format_seconds(event.wait_seconds)))
        elif isinstance(event, ImageRetrying):
            self.status_label.setText(tr("statusbar.auto_error_wait", int(event.wait_seconds)))
        elif isinstance(event, ImageCompleted):
            self._last_completed_request = self._running_request
            # 히스토리 끝(가장 최근 장)을 보고 있을 때만 새 이미지로 넘어간다. 예전 장을
            # 들여다보는 중이면 화면을 채 가지 않고 줄에만 붙인다.
            entry = HistoryEntry(path=event.path, request=event.request)
            if self._result_history.add(entry):
                self._show_history_entry(entry)
            self._sync_history_strip()
            # 저장 위치를 바로 확인할 수 있게 파일명 표시 + 전체 경로 툴팁
            self.status_label.setToolTip(event.path)
            self.enhance_panel.set_last_result(event.path)  # "최근 결과" 버튼이 쓴다
            # M3: Gallery — 새 이미지 자동 추가
            if self._gallery_view is not None:
                self._gallery_view.append_image(event.path)
        elif isinstance(event, JobFinished):
            continuing = False
            advance = self._advance_settings_batch_after_delay
            # 한 장짜리 생성이 끝난 것까지 알릴 필요는 없다 — 자리를 비울 만한 작업만 알린다.
            notable = self._job_total != 1 or self._settings_batch.active or self._scene_queue.active
            if self._scene_queue.active:
                # 씬 큐 도중 — 이 잡은 씬 하나(차례로) 또는 한 장(번갈아)이다.
                queued = self._scene_queue.job_finished(
                    completed=event.completed, error=event.error is not None, stopped=event.stopped
                )
                continuing = queued.continuing
                advance = self._advance_scene_queue_after_delay
                if not continuing:
                    event = dataclasses.replace(event, completed=queued.completed, stopped=queued.stopped)
            elif self._settings_batch.active:
                # 세팅별 연속 생성 도중 — 이 잡은 세팅 파일 하나로 만든 이미지 1장이다.
                progress = self._settings_batch.job_finished(
                    error=event.error is not None, stopped=event.stopped
                )
                continuing = progress.continuing
                if not continuing:
                    # 총 진행량은 이번 잡의 1장이 아니라 순환 전체의 누적 매수다.
                    event = dataclasses.replace(event, completed=progress.completed, stopped=progress.stopped)

            if not continuing:
                self._set_running(False)
                if event.error is not None:
                    key = _ERROR_TYPE_TO_KEY.get(event.error_type or "", "errors.generation_error")
                    self.status_label.setText(tr("statusbar.job_error", tr(key)))
                    if event.error_type == "ServerBlockedError":
                        # 같은 호스트라 태그 지식 요청도 함께 쉬어야 차단이 빨리 풀린다
                        self._tag_knowledge.pause(BLOCKED_PAUSE)
                elif event.stopped:
                    self.status_label.setText(tr("statusbar.job_stopped", event.completed))
                else:
                    self.status_label.setText(tr("statusbar.job_finished", event.completed))
                if notable or event.error is not None:
                    self._notify_finished()
            # M3: Credit Estimator — compute and store batch cost from observations
            # Precise Reference가 든 배치는 저장하지 않는다 — 측정값의 키는 해상도·스텝뿐이라,
            # 레퍼런스 장당 Anlas가 그 해상도의 "기본 비용"으로 섞여 이후 예상치를 부풀린다.
            # 레퍼런스 비용은 `_refresh_cost_estimate`가 표시할 때 따로 얹는다.
            measured_with_refs = self._running_request is not None and bool(
                self._running_request.character_refs
            )
            if event.credit_observations and event.completed > 0 and not measured_with_refs:
                size = self.target_size()
                steps = self.steps_spin.value()
                from ..core.credit_estimator import CreditObservation, images_between

                observations = [
                    obs
                    if isinstance(obs, CreditObservation)
                    else CreditObservation(
                        index=obs.index,
                        percent=obs.percent,
                        timestamp=obs.timestamp,
                        anlas=getattr(obs, "anlas", None),
                    )
                    for obs in event.credit_observations
                ]
                cost = self._credit_estimator.compute_batch_cost(
                    observations=observations,
                    # 완료 매수가 아니라 관측 사이의 장수 — 관측은 각 장이 끝난 뒤에 찍힌다
                    image_count=images_between(observations),
                    resolution=size,
                    steps=steps,
                )
                if cost is not None:
                    self._credit_estimator.store_cost(cost)
                    self._refresh_cost_estimate()
                # Update gauge with latest percent if observations available
                # (크레딧이 없는 계정은 percent가 비어 온다 — 그때는 게이지를 건드리지 않는다)
                if observations and observations[-1].percent is not None:
                    self._update_credit_gauge(observations[-1].percent)
            self.refresh_anlas()

            if continuing:
                # 일반 연속 생성과 같은 간격 규칙을 세팅 파일이 바뀌는 순간에도 지킨다.
                # count=1짜리 개별 잡은 자기 안에서 대기하지 않으므로 여기서 직접 기다린다.
                delay_ms = int(self.delay_spin.value() * 1000)
                if delay_ms > 0:
                    # 잡 안의 대기와 똑같이 상태바에 남은 간격을 보인다 — 비어 있으면 멈춘 줄 안다
                    self.status_label.setText(
                        tr("statusbar.auto_wait", _format_seconds(self.delay_spin.value()))
                    )
                    QTimer.singleShot(delay_ms, advance)
                else:
                    advance()

    def _advance_settings_batch_after_delay(self) -> None:
        """세팅별 연속 생성 간격 대기 후 호출 — 그사이 중지됐으면 순환을 끝낸다."""
        if not shiboken6.isValid(self):
            return  # 대기 중 창이 닫힌 경우 — QTimer가 죽은 위젯을 참조하면 세그폴트로 이어진다
        batch = self._settings_batch
        if not batch.active:
            return  # 대기 중 중지되었거나 이미 정리된 경우
        if batch.stop_requested or not self._advance_settings_batch():
            batch.reset()
            self._set_running(False)
            tr = self._i18n.get_text
            if batch.stop_requested:
                self.status_label.setText(tr("statusbar.job_stopped", batch.completed))
            else:
                self.status_label.setText(tr("statusbar.job_finished", batch.completed))
            self._notify_finished()

    def _notify_finished(self) -> None:
        """작업이 끝났음을 알린다 (옵션 → 생성). 다른 창을 보고 있어도 알 수 있게.

        `alert`는 창이 이미 앞에 있으면 아무 일도 하지 않는다 — 작업 표시줄 단추가
        깜빡이는 것은 다른 프로그램을 보고 있을 때뿐이다.
        """
        batch = self._settings.batch
        if batch.notify_flash:
            QApplication.alert(self)
        if batch.notify_sound:
            QApplication.beep()

    # ── 결과 히스토리 줄 ─────────────────────────────────

    def _show_history_entry(self, entry: HistoryEntry) -> None:
        """히스토리의 한 장을 결과 패널에 올린다 (이미지 + 그 장의 프롬프트 오버레이)."""
        self._overlay_request = entry.request  # type: ignore[assignment]
        self._refresh_result_overlay()
        self._show_image(entry.path)
        self.preview_label.setToolTip(entry.path)

    def _sync_history_strip(self) -> None:
        """썸네일 줄을 히스토리에 맞춘다. 결과가 없거나 보기 메뉴에서 껐으면 숨긴다."""
        history = self._result_history
        self.history_strip.set_entries([entry.path for entry in history.entries], history.cursor)
        self.history_strip.setVisible(self.result_history_action.isChecked() and len(history) > 0)
        self.history_prev_action.setEnabled(history.cursor > 0)
        self.history_next_action.setEnabled(0 <= history.cursor < len(history) - 1)

    def _on_history_selected(self, index: int) -> None:
        entry = self._result_history.select(index)
        if entry is not None:
            self._show_history_entry(entry)
            self._sync_history_strip()

    def _on_history_activated(self, index: int) -> None:
        """썸네일 더블클릭 — 그 이미지의 생성 정보를 연다."""
        entries = self._result_history.entries
        if 0 <= index < len(entries):
            self.open_image_info(entries[index].path)

    def _step_history(self, delta: int) -> None:
        """앞(-1)·뒤(+1) 결과로 옮긴다 (`Alt+←`/`Alt+→`)."""
        entry = self._result_history.step(delta)
        if entry is not None:
            self._show_history_entry(entry)
            self._sync_history_strip()

    # ── 결과 프롬프트 오버레이 (V4의 "프롬프트 결과 표시") ──────

    def _wire_result_overlay_toggle(self) -> None:
        """생성 바의 체크박스와 보기 메뉴 항목을 서로 따라가게 한다.

        `setChecked`는 값이 그대로면 시그널을 내지 않으므로 두 방향으로 이어도 되돌이가
        생기지 않는다. 상태의 출처는 액션 하나뿐이다 — 저장·복원도 액션만 본다.
        """
        self.result_overlay_check.toggled.connect(self.result_overlay_action.setChecked)
        self.result_overlay_action.toggled.connect(self.result_overlay_check.setChecked)
        self.result_overlay_check.setChecked(self.result_overlay_action.isChecked())

    def _on_result_overlay_toggled(self, on: bool) -> None:
        self._refresh_result_overlay()
        self.result_overlay.set_active(on)

    def _result_labels(self) -> ResultLabels:
        """오버레이가 쓰는 라벨을 지금 언어로 채운다 (core는 i18n을 모른다)."""
        tr = self._i18n.get_text
        return ResultLabels(
            prompt=tr("image_info.field_prompt"),
            negative=tr("image_info.field_negative"),
            character_n=tr("ui.character_n"),  # "캐릭터 {}" — core가 번호를 format으로 넣는다
            character_negative=tr("ui.undesired_content"),
            position_auto=tr("ui.position_auto"),
            model=tr("image_info.field_model"),
            size=tr("image_info.field_size"),
            seed=tr("image_info.field_seed"),
            steps=tr("image_info.field_steps"),
            scale=tr("image_info.field_scale"),
            rescale=tr("result.field_rescale"),
            sampler=tr("image_info.field_sampler"),
            scheduler=tr("result.field_scheduler"),
        )

    def _refresh_result_overlay(self) -> None:
        """오버레이 내용을 마지막 결과로 다시 만든다 (생성 직후·언어 전환 후)."""
        request = self._overlay_request
        if request is None:
            self.result_overlay.setPlainText(self._i18n.get_text("result.overlay_waiting"))
            return
        self.result_overlay.setPlainText(
            compose_result_summary(
                request, self._result_labels(), model_name=get_spec(request.model).api_name
            )
        )

    def _show_image(self, path: str) -> None:
        pixmap = QPixmap(path)
        if pixmap.isNull():
            return
        self.preview_label.setPixmap(pixmap)  # ZoomableImageView가 뷰포트에 맞춰 앉힌다

    # ── 새 버전 확인 ─────────────────────────────────────

    def check_for_updates(self, *, manual: bool) -> None:
        """백그라운드로 최신 릴리스를 확인한다 (Anlas 조회와 같은 패턴).

        manual=False(시작 시 자동)는 새 버전이 있을 때만 상태바에 조용히 알린다 —
        실행하자마자 모달을 띄우지 않는다.
        """
        if manual:
            self.status_label.setText(self._i18n.get_text("updates.checking"))

        def fetch() -> None:
            release = check_for_update(__version__)
            self._emit_safely(self._update_checked, release, manual)

        self._run_in_background(fetch, "naiauto-updates")

    def _on_update_checked(self, release: object, manual: bool) -> None:
        tr = self._i18n.get_text
        if not isinstance(release, ReleaseInfo):
            if manual:  # 최신이거나 확인 실패 — 자동 확인이면 아무 말도 하지 않는다
                self.status_label.setText(tr("updates.up_to_date", __version__))
            return

        self.status_label.setText(tr("updates.available", release.tag))
        if not manual:
            return  # 시작 시 확인은 상태바까지만
        answer = QMessageBox.question(
            self,
            tr("updates.menu"),
            tr("updates.available_body", release.tag, __version__),
            QMessageBox.StandardButton.Open | QMessageBox.StandardButton.Close,
            QMessageBox.StandardButton.Open,
        )
        if answer == QMessageBox.StandardButton.Open:
            QDesktopServices.openUrl(QUrl(release.url or RELEASES_PAGE))

    # ── Anlas (백그라운드 조회) ───────────────────────────

    def _run_in_background(self, fn: Callable[[], None], name: str) -> None:
        """조회를 백그라운드에서 돌린다 (UI를 막지 않기 위해).

        모든 백그라운드 조회가 이 한 곳을 지난다. 테스트는 이 메서드를 동기 실행으로
        바꿔 끼워, 창이 사라진 뒤 스레드가 시그널을 쏘는 경합을 아예 없앤다.
        """
        threading.Thread(target=fn, name=name, daemon=True).start()

    def _emit_safely(self, signal: SignalInstance, *args: object) -> None:
        """창이 아직 살아 있을 때만 시그널을 쏜다.

        조회가 끝나기 전에 창이 닫히면 알릴 곳이 없다. 파괴된 위젯에 emit하면 파이썬
        예외가 아니라 **세그폴트**가 나므로(CI에서 실제로 겪었다), 파이썬 쪽에서 먼저 막는다.
        """
        if not shiboken6.isValid(self):
            return
        try:
            signal.emit(*args)
        except RuntimeError:
            pass  # isValid 확인과 emit 사이에 닫힌 경우

    def refresh_anlas(self) -> None:
        def fetch() -> None:
            try:
                result = self._client.get_anlas()
            except Exception as e:
                result = e
            self._emit_safely(self._anlas_fetched, result)

        self._run_in_background(fetch, "naiauto-anlas")

    def _on_anlas_fetched(self, result: object) -> None:
        """보유 Anlas를 그대로 표시한다.

        V4.5까지는 Opus면 기본 해상도·28스텝 이하가 무제한이라 "∞"로 뭉갰지만,
        V5는 Opus도 자동 충전되는 별도 크레딧을 쓰고 소진되면 Anlas가 나간다.
        따라서 실제 잔액이 항상 보여야 한다. (V5 전용 크레딧 표시는 소모량을
        측정한 뒤 별도 인터페이스로 추가 예정 — PLANNING.md M3)
        """
        tr = self._i18n.get_text
        if not isinstance(result, dict):
            self.anlas_label.setText(f"{tr('misc.anlas')} {tr('misc.unknown')}")
            self.anlas_label.setToolTip("")
            return
        total = result.get("total", 0)
        text = f"{tr('misc.anlas')} {total:,}" if isinstance(total, int) else f"{tr('misc.anlas')} {total}"
        if result.get("opus"):
            text = f"{text}  ·  {tr('misc.opus')}"
        self.anlas_label.setText(text)
        self.anlas_label.setToolTip(
            tr("misc.anlas_breakdown", result.get("fixed", 0), result.get("purchased", 0))
        )
        self._show_usage(result.get("usage"))
        # M3: Update credit gauge after Anlas refresh
        usage = result.get("usage")
        if usage is not None and hasattr(usage, "percent"):
            self._update_credit_gauge(usage.percent)

    def _show_usage(self, usage: OpusUsage | None) -> None:
        """V5 생성 크레딧 게이지. 응답에 usage가 없으면 통째로 숨긴다."""
        tr = self._i18n.get_text
        self.usage_label.setVisible(usage is not None)
        self.usage_bar.setVisible(usage is not None)
        if usage is None:
            return
        self.usage_label.setText(tr("misc.usage_percent", usage.percent))
        self.usage_bar.setValue(max(0, min(100, usage.percent)))
        tooltip = [tr("misc.usage_title", usage.percent)]
        if usage.percent_per_day:
            tooltip.append(tr("misc.usage_refill", f"{usage.percent_per_day:.1f}"))
            tooltip.append(tr("misc.usage_next", _format_duration(usage.seconds_to_next_percent)))
        if usage.is_negative:
            tooltip.append(tr("misc.usage_negative"))
        self.usage_label.setToolTip("\n".join(tooltip))
        self.usage_bar.setToolTip("\n".join(tooltip))

    # ── i18n ─────────────────────────────────────────────

    def _set_language(self, code: str) -> None:
        self._i18n.set_language(code)
        self._settings.language = code

    def _on_language_changed(self, _code: str) -> None:
        self.retranslate()

    def retranslate(self) -> None:
        tr = self._i18n.get_text
        self.setWindowTitle(f"NAI-Auto-V5 v{__version__}")
        self.prompt_group.setTitle(tr("ui.prompt_group"))
        self.prompt_tabs.retranslate()
        self.model_label.setText(tr("ui.model"))
        self._refresh_model_labels()
        self._lock_fixed_settings()  # 잠금 툴팁도 번역한다
        self.resolution_panel.retranslate()
        self.ai_section.retranslate()
        self.sampler_label.setText(tr("image_options.sampler"))
        self.scheduler_label.setText(tr("advanced.noise_schedule"))
        self.steps_label.setText(tr("image_options.steps"))
        self.cfg_label.setText(tr("advanced.prompt_guidance"))
        self.rescale_label.setText(tr("advanced.prompt_guidance_rescale"))
        self.seed_label.setText(tr("image_options.seed"))
        self.seed_random_check.setText(tr("image_options.random"))
        self.uc_preset_label.setText(tr("ui.uc_preset"))
        self.quality_check.setText(tr("ui.quality_tags"))
        self.generate_group.setTitle(tr("generate.title"))
        self.count_label.setText(tr("batch.count"))
        self.delay_label.setText(tr("batch.delay"))
        self._refresh_quick_buttons()
        self.once_button.setText(tr("generate.once"))
        self.auto_button.setText(tr("generate.auto"))
        self.by_settings_button.setText(tr("generate.by_settings"))
        self.stop_button.setText(tr("generate.stop"))
        self._refresh_shortcut_tooltips()
        self._refresh_cost_estimate()
        self.character_prompts.retranslate()
        self.image_source.retranslate()
        self.enhance_panel.retranslate()
        self.precise_reference.retranslate()
        self.file_menu.setTitle(tr("menu.file"))
        self.login_action.setText(tr("menu.login"))
        self.accounts_action.setText(tr("menu.accounts"))
        self.login_label.setText(
            tr("statusbar.logged_in") if self._logged_in else tr("statusbar.before_login")
        )
        self.image_info_action.setText(tr("image_info.menu"))
        self.save_settings_action.setText(tr("menu.save_settings"))
        self.load_settings_action.setText(tr("menu.load_settings"))
        self.backup_export_action.setText(tr("backup.menu_export"))
        self.backup_import_action.setText(tr("backup.menu_import"))
        self.options_action.setText(tr("ui.options_menu"))
        self.view_menu.setTitle(tr("menu.view"))
        self.result_panel_action.setText(tr("menu.toggle_panel"))
        self.narrow_panel_action.setText(tr("menu.narrow_panel"))
        self.reset_layout_action.setText(tr("menu.reset_layout"))
        self.lock_sections_action.setText(tr("menu.lock_sections"))
        self.lock_sections_action.setToolTip(tr("menu.lock_sections_hint"))
        self.section_list.retranslate()
        self.generate_dock.retranslate()
        self.image_source_action.setText(tr("image_source.menu"))
        self.enhance_action.setText(tr("enhance.menu"))
        self.precise_reference_action.setText(tr("precise_reference.menu"))
        self.result_overlay_action.setText(tr("result.overlay_toggle"))
        self.result_overlay_check.setText(tr("result.overlay_toggle"))
        self.result_overlay_check.setToolTip(tr("result.overlay_toggle_hint"))
        self.result_history_action.setText(tr("result.history_toggle"))
        self.history_prev_action.setText(tr("result.history_prev"))
        self.history_next_action.setText(tr("result.history_next"))
        self.tools_menu.setTitle(tr("menu.tools"))
        self.log_action.setText(tr("logs.menu"))
        self.measure_credit_action.setText(tr("logs.measure_credit"))
        self.measure_credit_action.setToolTip(tr("logs.measure_credit_hint"))
        # M3: WD14 / Presets / Gallery actions
        self.assistant_action.setText(tr("menu.prompt_assistant"))
        self.arena_action.setText(tr("menu.arena"))
        self.presets_action.setText(tr("menu.presets"))
        self.scene_queue_action.setText(tr("scene_queue.menu"))
        self.artist_combos_action.setText(tr("artist_combo.editor_menu"))
        for dialog in (self._scene_queue_dialog, self._artist_combo_dialog):
            if dialog is not None:
                dialog.retranslate()
        self.gallery_action.setText(tr("menu.gallery_view"))
        self.folders_menu.setTitle(tr("folders.title"))
        self.open_results_action.setText(tr("folders.results"))
        self.open_wildcards_action.setText(tr("folders.wildcards"))
        self.open_presets_action.setText(tr("folders.presets"))
        self.open_arena_action.setText(tr("folders.arena"))
        self.etc_menu.setTitle(tr("menu.etc"))
        self.update_action.setText(tr("updates.menu"))
        self.language_menu.setTitle(tr("menu.languages"))
        if self.preview_label.pixmap().isNull():
            self.preview_label.setText(f"{tr('result.no_image')}\n\n{tr('image_info.drop_hint')}")
        if not self.status_label.text():
            self.status_label.setText(tr("statusbar.idle"))
        self._refresh_result_overlay()  # 오버레이 본문도 바뀐 언어로 다시 만든다

    _job_total: int | None = None
    _is_running: bool = False
