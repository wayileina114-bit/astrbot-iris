"""Astrbot 核心生命周期管理类, 负责管理 AstrBot 的启动、停止、重启等操作.

该类负责初始化各个组件, 包括 ProviderManager、PlatformManager、ConversationManager、PluginManager、PipelineScheduler、EventBus等。
该类还负责加载和执行插件, 以及处理事件总线的分发。

工作流程:
1. 初始化所有组件
2. 启动事件总线和任务, 所有任务都在这里运行
3. 执行启动完成事件钩子
"""

import asyncio
import os
import threading
import time
import traceback
from asyncio import Queue
from pathlib import Path

from astrbot.api import logger, sp
from astrbot.core import LogBroker, LogManager
from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
from astrbot.core.computer.computer_client import shutdown_local_booter
from astrbot.core.config.default import VERSION
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.cron import CronJobManager
from astrbot.core.db import BaseDatabase
from astrbot.core.desktop_runtime import (
    DESKTOP_MANAGED_RESTART_MESSAGE,
    is_desktop_managed_backend,
)
from astrbot.core.knowledge_base.kb_mgr import KnowledgeBaseManager
from astrbot.core.persona_mgr import PersonaManager
from astrbot.core.pipeline.scheduler import PipelineContext, PipelineScheduler
from astrbot.core.platform.button_interaction import (
    configure_button_callback_registry,
)
from astrbot.core.platform.manager import PlatformManager
from astrbot.core.platform_message_history_mgr import PlatformMessageHistoryManager
from astrbot.core.process_restart import restart_process
from astrbot.core.provider.manager import ProviderManager
from astrbot.core.star.context import Context
from astrbot.core.star.star_handler import EventType, star_handlers_registry, star_map
from astrbot.core.star.star_manager import PluginManager
from astrbot.core.subagent_orchestrator import SubAgentOrchestrator
from astrbot.core.umop_config_router import UmopConfigRouter
from astrbot.core.updater import AstrBotUpdater
from astrbot.core.utils.event_loop_diagnostics import (
    create_event_loop_diagnostic_tasks,
)
from astrbot.core.utils.llm_metadata import update_llm_metadata
from astrbot.core.utils.migra_helper import migra
from astrbot.core.utils.temp_dir_cleaner import TempDirCleaner

from . import astrbot_config, html_renderer
from .event_bus import EventBus


class AstrBotCoreLifecycle:
    """AstrBot 核心生命周期管理类, 负责管理 AstrBot 的启动、停止、重启等操作.

    该类负责初始化各个组件, 包括 ProviderManager、PlatformManager、ConversationManager、PluginManager、PipelineScheduler、
    EventBus 等。
    该类还负责加载和执行插件, 以及处理事件总线的分发。
    """

    def __init__(self, log_broker: LogBroker, db: BaseDatabase) -> None:
        self.log_broker = log_broker  # 初始化日志代理
        self.astrbot_config = astrbot_config  # 初始化配置
        self.db = db  # 初始化数据库

        self.subagent_orchestrator: SubAgentOrchestrator | None = None
        self.cron_manager: CronJobManager | None = None
        self.temp_dir_cleaner: TempDirCleaner | None = None
        self._default_chat_provider_warning_emitted = False

        # 设置代理
        proxy_config = self.astrbot_config.get("http_proxy", "")
        if proxy_config != "":
            os.environ["https_proxy"] = proxy_config
            os.environ["http_proxy"] = proxy_config
            logger.debug("Using the configured HTTP proxy.")
            # 设置 no_proxy
            no_proxy_list = self.astrbot_config.get("no_proxy", [])
            os.environ["no_proxy"] = ",".join(no_proxy_list)
        else:
            # Clear system proxy variables to avoid interfering with localhost requests.
            has_system_proxy = "https_proxy" in os.environ or "http_proxy" in os.environ
            if has_system_proxy:
                logger.warning(
                    "System http_proxy/https_proxy environment variables were detected, "
                    "but AstrBot has no proxy configured. Clearing the proxy variables "
                    "and setting no_proxy to localhost,127.0.0.1,::1 so local API "
                    "requests bypass the proxy. Configure http_proxy in AstrBot if a "
                    "proxy is required."
                )
            if "https_proxy" in os.environ:
                del os.environ["https_proxy"]
            if "http_proxy" in os.environ:
                del os.environ["http_proxy"]
            if "no_proxy" in os.environ:
                del os.environ["no_proxy"]
            # Always bypass proxies for loopback addresses used by local APIs.
            os.environ["no_proxy"] = "localhost,127.0.0.1,::1"
            logger.debug("HTTP proxy cleared, no_proxy set to localhost")

    async def _init_or_reload_subagent_orchestrator(self) -> None:
        """Create (if needed) and reload the subagent orchestrator from config.

        This keeps lifecycle wiring in one place while allowing the orchestrator
        to manage enable/disable and tool registration details.
        """
        try:
            if self.subagent_orchestrator is None:
                self.subagent_orchestrator = SubAgentOrchestrator(
                    self.provider_manager.llm_tools,
                    self.persona_mgr,
                )
            await self.subagent_orchestrator.reload_from_config(
                self.astrbot_config.get("subagent_orchestrator", {}),
            )
        except Exception as e:
            logger.error(f"Subagent orchestrator init failed: {e}", exc_info=True)

    def _warn_about_unset_default_chat_provider(self) -> None:
        if self._default_chat_provider_warning_emitted:
            return

        pm = getattr(self, "provider_manager", None)
        if not pm:
            return

        providers = pm.provider_insts
        if len(providers) == 0:
            return

        default_id = getattr(pm, "default_chat_provider_id", "")
        fallback = pm.curr_provider_inst or providers[0]
        fallback_id = fallback.provider_config.get("id") or "unknown"

        if not default_id:
            if len(providers) <= 1:
                return
            self._default_chat_provider_warning_emitted = True
            logger.warning(
                "Detected %d enabled chat providers but `agent_runner.config.model.provider_id` is empty. "
                "AstrBot will use `%s` as the startup fallback chat provider. "
                "Set a default chat model in the WebUI configuration page to avoid unexpected provider switching.",
                len(providers),
                fallback_id,
            )
            return

        found = any((p.provider_config.get("id") == default_id) for p in providers)
        if not found:
            self._default_chat_provider_warning_emitted = True
            logger.warning(
                "Configured Agent Runner model provider ID `%s` does not match an enabled provider. "
                "AstrBot will use `%s` as the fallback chat provider. "
                "Please check the WebUI configuration page.",
                default_id,
                fallback_id,
            )

    async def initialize(self) -> None:
        """初始化 AstrBot 核心生命周期管理类.

        负责初始化各个组件, 包括 ProviderManager、PlatformManager、ConversationManager、PluginManager、PipelineScheduler、EventBus、AstrBotUpdater等。
        """
        # 初始化日志代理
        logger.info("AstrBot v" + VERSION)
        if os.environ.get("TESTING", ""):
            LogManager.configure_logger(
                logger, self.astrbot_config, override_level="DEBUG"
            )
        else:
            LogManager.configure_logger(logger, self.astrbot_config)

        await self.db.initialize()
        button_callback_db_path = getattr(self.db, "db_path", None)
        if isinstance(button_callback_db_path, (str, Path)):
            configure_button_callback_registry(button_callback_db_path)
        if sp.db_helper is self.db:
            await sp.initialize()

        await html_renderer.initialize()

        # 初始化 UMOP 配置路由器
        self.umop_config_router = UmopConfigRouter(sp=sp)
        await self.umop_config_router.initialize()

        # 初始化 AstrBot 配置管理器
        self.astrbot_config_mgr = AstrBotConfigManager(
            default_config=self.astrbot_config,
            ucr=self.umop_config_router,
            sp=sp,
        )
        await self.astrbot_config_mgr.initialize()
        self.temp_dir_cleaner = TempDirCleaner(
            max_size_getter=lambda: self.astrbot_config_mgr.default_conf.get(
                TempDirCleaner.CONFIG_KEY,
                TempDirCleaner.DEFAULT_MAX_SIZE,
            ),
        )

        # apply migration
        try:
            await migra(
                self.db,
                self.astrbot_config_mgr,
                self.umop_config_router,
                self.astrbot_config_mgr,
            )
        except Exception as e:
            logger.error(f"AstrBot migration failed: {e!s}")
            logger.error(traceback.format_exc())

        # 初始化事件队列
        self.event_queue = Queue()

        # 初始化人格管理器
        self.persona_mgr = PersonaManager(self.db, self.astrbot_config_mgr)
        await self.persona_mgr.initialize()

        # 初始化供应商管理器
        self.provider_manager = ProviderManager(
            self.astrbot_config_mgr,
            self.db,
            self.persona_mgr,
        )

        # 初始化平台管理器
        self.platform_manager = PlatformManager(self.astrbot_config, self.event_queue)

        # 初始化对话管理器
        self.conversation_manager = ConversationManager(self.db)

        # 初始化平台消息历史管理器
        self.platform_message_history_manager = PlatformMessageHistoryManager(self.db)

        # 初始化知识库管理器
        self.kb_manager = KnowledgeBaseManager(self.provider_manager)

        # 初始化 CronJob 管理器
        self.cron_manager = CronJobManager(self.db)

        # Dynamic subagents (handoff tools) from config.
        await self._init_or_reload_subagent_orchestrator()

        # 初始化提供给插件的上下文
        self.star_context = Context(
            self.event_queue,
            self.astrbot_config,
            self.db,
            self.provider_manager,
            self.platform_manager,
            self.conversation_manager,
            self.platform_message_history_manager,
            self.persona_mgr,
            self.astrbot_config_mgr,
            self.kb_manager,
            self.cron_manager,
            self.subagent_orchestrator,
        )
        self.star_context.html_renderer = html_renderer
        self.cron_manager.ctx = self.star_context

        # 初始化插件管理器
        self.plugin_manager = PluginManager(self.star_context, self.astrbot_config)

        # 扫描、注册插件、实例化插件类
        await self.plugin_manager.reload()

        # 根据配置实例化各个 Provider
        self._default_chat_provider_warning_emitted = False
        await self.provider_manager.initialize()
        self._warn_about_unset_default_chat_provider()

        await self.kb_manager.initialize()

        # 初始化消息事件流水线调度器
        self.pipeline_scheduler_mapping = await self.load_pipeline_scheduler()

        # 初始化更新器
        self.astrbot_updater = AstrBotUpdater()

        # 初始化事件总线
        self.event_bus = EventBus(
            self.event_queue,
            self.pipeline_scheduler_mapping,
            self.astrbot_config_mgr,
        )

        # 记录启动时间
        self.start_time = int(time.time())

        # 初始化当前任务列表
        self.curr_tasks: list[asyncio.Task] = []

        # 根据配置实例化各个平台适配器
        await self.platform_manager.initialize()

        # 初始化关闭控制面板的事件
        self.dashboard_shutdown_event = asyncio.Event()

        self.curr_tasks.append(asyncio.create_task(update_llm_metadata(), name="llm_metadata"))

    def _load(self) -> None:
        """加载事件总线和任务并初始化."""
        # 创建一个异步任务来执行事件总线的 dispatch() 方法
        # dispatch是一个无限循环的协程, 从事件队列中获取事件并处理
        event_bus_task = asyncio.create_task(
            self.event_bus.dispatch(),
            name="event_bus",
        )
        cron_task = None
        if self.cron_manager:
            cron_task = asyncio.create_task(
                self.cron_manager.start(self.star_context),
                name="cron_manager",
            )
        temp_dir_cleaner_task = None
        if self.temp_dir_cleaner:
            temp_dir_cleaner_task = asyncio.create_task(
                self.temp_dir_cleaner.run(),
                name="temp_dir_cleaner",
            )
        diagnostic_tasks = create_event_loop_diagnostic_tasks()

        # 把插件中注册的所有协程函数注册到事件总线中并执行
        extra_tasks = []
        for task in self.star_context._register_tasks:
            extra_tasks.append(asyncio.create_task(task, name=task.__name__))  # type: ignore

        tasks_ = [
            event_bus_task,
            *diagnostic_tasks,
            *(extra_tasks if extra_tasks else []),
        ]
        if cron_task:
            tasks_.append(cron_task)
        if temp_dir_cleaner_task:
            tasks_.append(temp_dir_cleaner_task)
        for task in tasks_:
            self.curr_tasks.append(
                asyncio.create_task(self._task_wrapper(task), name=task.get_name()),
            )

        self.start_time = int(time.time())

    async def _task_wrapper(self, task: asyncio.Task) -> None:
        """异步任务包装器, 用于处理异步任务执行中出现的各种异常.

        Args:
            task (asyncio.Task): 要执行的异步任务

        """
        try:
            await task
        except asyncio.CancelledError:
            pass  # 任务被取消, 静默处理
        except Exception as e:
            # 获取完整的异常堆栈信息, 按行分割并记录到日志中
            logger.error(f"------- 任务 {task.get_name()} 发生错误: {e}")
            for line in traceback.format_exc().split("\n"):
                logger.error(f"|    {line}")
            logger.error("-------")

    async def start(self) -> None:
        """启动 AstrBot 核心生命周期管理类.

        用load加载事件总线和任务并初始化, 执行启动完成事件钩子
        """
        if getattr(self, "_shutdown_task", None) is not None:
            return
        self._load()
        logger.info("AstrBot started.")

        # 执行启动完成事件钩子
        handlers = star_handlers_registry.get_handlers_by_event_type(
            EventType.OnAstrBotLoadedEvent,
        )
        for handler in handlers:
            if getattr(self, "_shutdown_task", None) is not None:
                return
            try:
                logger.info(
                    f"hook(on_astrbot_loaded) -> {star_map[handler.handler_module_path].name} - {handler.handler_name}",
                )
                await handler.handler()
            except Exception:
                logger.error(traceback.format_exc())

        # 同时运行curr_tasks中的所有任务
        await asyncio.gather(*self.curr_tasks, return_exceptions=True)

    async def _drain_event_bus(
        self,
        *,
        timeout: float = 10.0,
        exclude_tasks: set[asyncio.Task] | None = None,
    ) -> None:
        """Drain or cancel pending pipeline tasks before tearing down shared state."""
        event_bus = getattr(self, "event_bus", None)
        if event_bus is None:
            return
        current_task = asyncio.current_task()
        excluded = set(exclude_tasks or ())
        if current_task is not None:
            excluded.add(current_task)
        still_running = {
            t
            for t in list(event_bus._pending_tasks)
            if not t.done() and t not in excluded
        }
        deadline = asyncio.get_running_loop().time() + timeout
        while still_running:
            # A pipeline task may itself request shutdown, including while
            # another request is already draining this bus. Never join a waiter.
            still_running.difference_update(getattr(self, "_shutdown_waiters", ()))
            remaining = deadline - asyncio.get_running_loop().time()
            if not still_running or remaining <= 0:
                break
            _, still_running = await asyncio.wait(still_running, timeout=min(remaining, 0.1))
        if still_running:
            for task in still_running:
                task.cancel()
            done, lingering = await asyncio.wait(
                still_running, timeout=max(0.1, min(timeout, 5.0))
            )
            for task in done:
                if not task.cancelled():
                    try:
                        task.exception()
                    except asyncio.CancelledError:
                        pass
            if lingering:
                logger.warning(
                    "%d event bus task(s) did not finish after cancellation",
                    len(lingering),
                )

    async def stop(self) -> None:
        """Join a single shutdown even when restart and the loader finish together."""
        caller = asyncio.current_task()
        task = getattr(self, "_shutdown_task", None)
        if task is None:
            self._shutdown_waiters = set()
            task = self._shutdown_task = asyncio.create_task(
                self._shutdown(caller), name="core_shutdown"
            )
        if task is caller:
            return
        self._shutdown_waiters.add(caller)
        try:
            await asyncio.shield(task)
        finally:
            self._shutdown_waiters.discard(caller)

    async def _shutdown(self, caller: asyncio.Task | None) -> None:
        """Drain workers before closing shared resources, including on partial startup.

        Args:
            caller: Initiating task, which must not be cancelled or joined here.
        """
        from astrbot.core.utils.trace_store import close_trace_store

        async def close(label, callback, *args, **kwargs):
            if callback is None:
                return
            try:
                await callback(*args, **kwargs)
            except Exception as exc:
                logger.warning("Shutdown of %s failed (%s)", label, type(exc).__name__)

        shutdown = getattr(self, "dashboard_shutdown_event", None)
        if shutdown is not None:
            shutdown.set()
        await close("temp cleaner", getattr(getattr(self, "temp_dir_cleaner", None), "stop", None))
        workers = [
            t for t in getattr(self, "curr_tasks", ())
            if t is not caller and t not in self._shutdown_waiters
        ]
        for task in workers:
            task.cancel()
        await close(
            "event bus",
            self._drain_event_bus,
            exclude_tasks={caller} if caller is not None else None,
        )
        await close("cron", getattr(getattr(self, "cron_manager", None), "shutdown", None))
        pending = [task for task in workers if not task.done()]
        if pending:
            _, lingering = await asyncio.wait(pending, timeout=5.0)
            for task in lingering:
                logger.warning("Task %s did not finish before shutdown", task.get_name())
        for task in workers:
            if task.done() and not task.cancelled() and (error := task.exception()):
                logger.warning("Task %s failed (%s)", task.get_name(), type(error).__name__)

        await close("local booter", shutdown_local_booter)
        platform_state = getattr(getattr(self, "star_context", None), "platform_state", None)
        await close("platform state", getattr(platform_state, "close", None))
        plugins = getattr(self, "plugin_manager", None)
        if plugins is not None:
            for plugin in list(plugins.context.get_all_stars()):
                await close("plugin", plugins._terminate_plugin, plugin)
        for attr in ("provider_manager", "platform_manager", "kb_manager"):
            await close(attr, getattr(getattr(self, attr, None), "terminate", None))
        if sp.db_helper is self.db:
            await close("preferences", sp.close)
        await close("trace store", asyncio.to_thread, close_trace_store)
        db_close = getattr(self.db, "close", None)
        if not callable(db_close):
            db_close = getattr(getattr(self.db, "engine", None), "dispose", None)
        await close("database", db_close)

    async def restart(self) -> None:
        """Shut down once and keep the restart handoff alive until process replacement."""
        if is_desktop_managed_backend():
            raise RuntimeError(DESKTOP_MANAGED_RESTART_MESSAGE)
        await self.stop()
        if not getattr(self, "_restart_started", False):
            threading.Thread(
                target=restart_process, name="restart", daemon=False
            ).start()
            self._restart_started = True

    def load_platform(self) -> list[asyncio.Task]:
        """加载平台实例并返回所有平台实例的异步任务列表"""
        tasks = []
        platform_insts = self.platform_manager.get_insts()
        for platform_inst in platform_insts:
            tasks.append(
                asyncio.create_task(
                    platform_inst.run(),
                    name=f"{platform_inst.meta().id}({platform_inst.meta().name})",
                ),
            )
        return tasks

    async def load_pipeline_scheduler(self) -> dict[str, PipelineScheduler]:
        """加载消息事件流水线调度器.

        Returns:
            dict[str, PipelineScheduler]: 平台 ID 到流水线调度器的映射

        """
        mapping = {}
        for conf_id, ab_config in self.astrbot_config_mgr.confs.items():
            scheduler = PipelineScheduler(
                PipelineContext(ab_config, self.plugin_manager, conf_id, self.db),
            )
            await scheduler.initialize()
            mapping[conf_id] = scheduler
        return mapping

    async def reload_pipeline_scheduler(self, conf_id: str) -> None:
        """重新加载消息事件流水线调度器.

        Returns:
            dict[str, PipelineScheduler]: 平台 ID 到流水线调度器的映射

        """
        ab_config = self.astrbot_config_mgr.confs.get(conf_id)
        if not ab_config:
            raise ValueError(f"配置文件 {conf_id} 不存在")
        scheduler = PipelineScheduler(
            PipelineContext(ab_config, self.plugin_manager, conf_id, self.db),
        )
        await scheduler.initialize()
        self.pipeline_scheduler_mapping[conf_id] = scheduler
