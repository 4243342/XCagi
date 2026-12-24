import 'dart:async';

import 'package:animations/animations.dart';
import 'package:flutter/material.dart';
import 'package:skeletonizer/skeletonizer.dart';

import '../../api/mobile_models.dart';
import '../../api/mobile_session_store.dart';
import '../../data/mobile_repository.dart';
import '../../data/mobile_repository_scope.dart';
import '../../models/conversation.dart';
import '../../policy/pinned_ids.dart';
import '../../theme/app_theme.dart';
import '../../theme/app_icons.dart';
import '../../widgets/app_avatar.dart';
import '../../theme/design_tokens.generated.dart';
import '../../widgets/we_ui.dart';
import '../approval/native_approval_workspace.dart';
import '../business/native_catalog_screen.dart';
import '../business/native_inventory_screen.dart';
import '../business/native_orders_screen.dart';
import '../business/native_materials_screen.dart';
import '../chat/chat_screen.dart';
import '../circle/ai_circle_screen.dart';
import '../scan/scan_qr_screen.dart';
import '../tasks/task_list_screen.dart';
import '../webview/desktop_tool_webview_screen.dart';
import '../workspace/employee_workspace_screen.dart';

String? nativeMaterialsModForPath(String path) {
  final uri = Uri.tryParse(path);
  if (uri == null || uri.hasScheme || uri.hasAuthority) return null;
  final match =
      RegExp(r'^/(?:mod/([a-zA-Z0-9_-]+)/)?materials/?$').firstMatch(uri.path);
  return match == null ? null : match[1] ?? '';
}

String? nativeInventoryModForPath(String path) {
  final route = Uri.tryParse(path);
  if (route == null ||
      route.hasScheme ||
      route.hasAuthority ||
      route.hasQuery ||
      route.hasFragment) {
    return null;
  }
  final match = RegExp(r'^/(?:mod/(xcagi-erp-domain-bridge)/)?inventory/?$')
      .firstMatch(route.path);
  return match == null ? null : match[1] ?? '';
}

const _discoverNativeRouteMap = <String, String>{
  'ai-circle': 'circle',
  'employee-workflow': 'employee_workspace',
  'workflow-employee-space': 'employee_workspace',
  'tasks': 'tasks',
  'approval-hub': 'approval',
  'photo-files': 'assistant_attachments',
  'pair-desktop': 'scan',
};
const _discoverHiddenKeys = {'chat', 'im', 'admin-entitlements'};
const _groups = {
  'tasks': '待办与任务',
  'business': '业务应用',
  'data': '资料与数据',
  'community': 'AI交流',
};
const _authorizedRouteFallbacks = {
  'employee-workflow': '/workflow-employee-space',
  'business-docking': '/business-docking',
  'ai-ecosystem': '/ai-ecosystem',
};
const _staticItems = [
  _WorkbenchItem('pair-desktop', '扫码绑定电脑', 'computer', Icons.qr_code_scanner,
      subtitle: '连接你的桌面端'),
  _WorkbenchItem('ai-circle', 'AI交流圈', 'community', AppIcons.talk,
      subtitle: '看看员工动态与交流'),
  _WorkbenchItem('tasks', '任务', 'tasks', AppIcons.tasks, subtitle: '查看进度与处理结果'),
  _WorkbenchItem('approval-hub', '审批', 'tasks', AppIcons.approval,
      subtitle: '查看需要你确认的事项'),
  _WorkbenchItem(
    'photo-files',
    '拍照与文件',
    'data',
    AppIcons.photo,
    subtitle: '识别图片或分析文件',
  ),
];

@visibleForTesting
Map<String, String> flutterDiscoverNativeRouteMapForTest() =>
    Map.unmodifiable(_discoverNativeRouteMap);
@visibleForTesting
Set<String> flutterDiscoverHiddenKeysForTest() =>
    Set.unmodifiable(_discoverHiddenKeys);

class DiscoverScreen extends StatefulWidget {
  const DiscoverScreen({super.key, this.repository, this.onOpenWork, this.assistantName = '小C'});
  final MobileRepository? repository;
  final VoidCallback? onOpenWork;
  final String assistantName;
  @override
  State<DiscoverScreen> createState() => _DiscoverScreenState();
}

class _DiscoverScreenState extends State<DiscoverScreen> {
  late final MobileRepository _repository;
  late Future<List<MobileNavMenuItem>> _navMenuFuture;
  late Future<List<MobileDesktopDevice>> _devicesFuture;
  StreamSubscription<MobileSessionData>? _sessionSubscription;
  String? _sessionKey, _search;

  @override
  void initState() {
    super.initState();
    _repository = MobileRepositoryScope.resolve(
      context,
      explicit: widget.repository,
    );
    _navMenuFuture = _loadScoped(_repository.loadNavMenu);
    _devicesFuture = _loadScoped(_repository.loadDesktopDevices);
    _sessionSubscription = _repository.client.sessionChanges.listen((session) {
      final next =
          '${_repository.client.authGeneration}|${session.serverMode}|${session.fhdHost}|${session.localBaseUrl}';
      final previous = _sessionKey;
      _sessionKey = next;
      if (mounted && previous != null && previous != next) {
        _search = null;
        unawaited(_refresh());
      }
    });
  }

  @override
  void dispose() {
    _sessionSubscription?.cancel();
    super.dispose();
  }

  Future<List<T>> _loadScoped<T>(Future<List<T>> Function() load) async {
    final api = _repository.client;
    final generation = api.authGeneration;
    final base = await api.resolveSessionBaseUrl();
    if (generation != api.authGeneration) throw StateError('账号已切换，请刷新');
    final result = await load();
    final currentBase = await api.resolveSessionBaseUrl();
    if (generation != api.authGeneration || base != currentBase) {
      throw StateError('账号或连接已切换，请刷新');
    }
    return result;
  }

  Future<void> _refresh() async {
    final nav = _loadScoped(_repository.loadNavMenu);
    final devices = _loadScoped(_repository.loadDesktopDevices);
    setState(() {
      _navMenuFuture = nav;
      _devicesFuture = devices;
    });
    await Future.wait([
      nav,
      devices,
    ]).then<void>((_) {}, onError: (Object _, StackTrace __) {});
  }

  @override
  Widget build(BuildContext context) => ColoredBox(
        color: AppTheme.colors(context).page,
        child: SafeArea(
          bottom: false,
          child: Column(
            children: [
              WeTopBar(
                title: '工作台', floating: true, background: AppTheme.colors(context).page,
                titleWidget: AnimatedSwitcher(
                  duration: AppTheme.motionDuration(context),
                  transitionBuilder: (child, animation) => FadeScaleTransition(animation: animation, child: child),
                  child: _search == null
                      ? Align(alignment: Alignment.centerLeft, child: Text('工作台',
                          style: Theme.of(context).textTheme.titleLarge?.copyWith(fontSize: 26, fontWeight: FontWeight.w700, letterSpacing: -.6)))
                      : Padding(padding: const EdgeInsets.only(right: 10), child: TextField(
                          autofocus: true, textInputAction: TextInputAction.search,
                          decoration: InputDecoration(
                            filled: true, fillColor: AppTheme.colors(context).surface,
                            prefixIcon: const Icon(Icons.search_rounded), hintText: '搜索应用和工具',
                            border: const OutlineInputBorder(borderSide: BorderSide.none,
                                borderRadius: BorderRadius.all(Radius.circular(32))),
                          ),
                          onChanged: (value) => setState(() => _search = value.trim().toLowerCase()),
                        )),
                ),
                actions: [
                  if (_search == null)
                    IconButton(onPressed: _refresh, icon: const Icon(Icons.refresh_rounded), tooltip: '刷新工作台'),
                  IconButton(
                    tooltip: _search == null ? '搜索工作台' : '关闭搜索',
                    icon: Icon(_search == null ? Icons.search_rounded : Icons.close_rounded),
                    onPressed: () => setState(() => _search = _search == null ? '' : null),
                  ),
                ],
              ),
              Expanded(
                child: FutureBuilder<List<MobileNavMenuItem>>(
                  future: _navMenuFuture,
                  builder: (context, nav) =>
                      FutureBuilder<List<MobileDesktopDevice>>(
                    future: _devicesFuture,
                    builder: (context, devices) => _content(nav, devices),
                  ),
                ),
              ),
            ],
          ),
        ),
      );

  Widget _content(
    AsyncSnapshot<List<MobileNavMenuItem>> nav,
    AsyncSnapshot<List<MobileDesktopDevice>> devices,
  ) {
    final loading = nav.connectionState != ConnectionState.done;
    final items = {for (final item in _staticItems) item.key: item};
    if (!loading && !nav.hasError) {
      for (final item in nav.data ?? const <MobileNavMenuItem>[]) {
        if (_discoverHiddenKeys.contains(item.key)) continue;
        final group = _groups.containsKey(item.mobileGroup) ||
                item.mobileGroup == 'computer'
            ? item.mobileGroup
            : 'business';
        final existing = items[item.key];
        items[item.key] = _WorkbenchItem(
          item.key,
          item.name,
          existing?.group ?? group,
          existing?.icon ?? _iconFor(item),
          path: item.path.trim().isNotEmpty
              ? _nativeBusinessPath(item.path, nav.data ?? const [])
              : _authorizedRouteFallbacks[item.key] ?? existing?.path ?? '',
          requiresDesktop: item.requiresDesktop,
          employeeGraphPath: item.employeeGraphPath,
          subtitle: existing?.subtitle ?? '',
        );
      }
    }
    final query = _search ?? '';
    final shortcuts = [
      for (final key in const ['tasks', 'approval-hub', 'photo-files', 'ai-circle'])
        if (!items[key]!.requiresDesktop) items[key]!,
    ];
    final groups = {
      for (final group in _groups.keys)
        group: items.values.where((item) => item.group == group && !shortcuts.contains(item)).toList(),
    };
    final results = items.values.where((item) =>
        '${item.title} ${item.subtitle}'.toLowerCase().contains(query));
    return RefreshIndicator(
      onRefresh: _refresh,
      child: ListView(
        keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.only(bottom: DesignTokens.spacingXxl),
        children: [
          if (!loading && nav.hasError)
            Padding(
              padding: const EdgeInsets.only(top: DesignTokens.spacingLg),
              child: WeCellGroup(children: [
                _status(
                  '应用加载失败',
                  '任务与基础入口仍可使用',
                  () => setState(() {
                    _navMenuFuture = _loadScoped(_repository.loadNavMenu);
                  }),
                ),
              ]),
            ),
          if (query.isNotEmpty) ...[
            const WeSectionCaption('搜索结果'),
            WeCellGroup(children: [
              for (final item in results) _itemCell(item, devices),
              if (results.isEmpty)
                _status(loading ? '正在读取业务应用…' : '没有找到匹配的入口', '', null),
            ]),
          ] else ...[
            if (_search == null) _assistantCard(),
            if (shortcuts.isNotEmpty) _shortcuts(shortcuts),
            for (final group in _groups.entries)
              if (group.key == 'business' || groups[group.key]!.isNotEmpty) ...[
              _heading(group.value),
              if (groups[group.key]!.isNotEmpty)
                _groupPanel(groups[group.key]!, devices)
              else if (loading)
                _loadingSurface('applications', '正在读取业务应用…', WeCellGroup(children: [
                  for (var index = 0; index < 2; index++)
                    _itemCell(_WorkbenchItem('loading-$index', '应用入口名称', 'business', Icons.apps), devices),
                ]))
              else
                WeCellGroup(children: [
                  _status(nav.hasError ? '业务应用暂时无法读取' : '暂无可用业务应用', '', null),
                ]),
            ],
            _heading('我的电脑'),
            _devicePanel(devices),
            const SizedBox(height: DesignTokens.spacingSm),
            WeCellGroup(children: [
              for (final item in items.values.where((item) => item.group == 'computer'))
                _itemCell(item, devices),
            ]),
          ],
        ],
      ),
    );
  }

  Widget _heading(String title) => Padding(
    padding: const EdgeInsets.fromLTRB(20, 22, 20, 10),
    child: Text(title, style: Theme.of(context).textTheme.titleMedium?.copyWith(fontWeight: FontWeight.w600)),
  );

  Widget _assistantCard() {
    final colors = AppTheme.colors(context);
    final text = Theme.of(context).textTheme;
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 14, 16, 18),
      child: OpenContainer<void>(
        closedElevation: 0, openElevation: 0,
        closedColor: colors.surface, openColor: colors.surface,
        closedShape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(22)),
        transitionDuration: AppTheme.motionDuration(context, milliseconds: 360),
        openBuilder: (_, __) => _assistant(),
        closedBuilder: (context, open) => Ink(
          decoration: BoxDecoration(gradient: RadialGradient(
            center: Alignment.topLeft, radius: 2.9,
            colors: [Color.alphaBlend(colors.brand.withValues(alpha: .18), colors.surface),
              colors.surface, Color.alphaBlend(colors.brandGradientEnd.withValues(alpha: .14), colors.surface)],
          )),
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 20),
            child: Row(children: [
              AssistantPortrait(widget.assistantName, size: 50),
              const SizedBox(width: 16),
              Expanded(child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                Text('问${widget.assistantName}', style: text.titleLarge?.copyWith(fontWeight: FontWeight.w700)),
                const SizedBox(height: 4),
                Text('开启对话', style: text.bodyMedium?.copyWith(color: colors.textSecondary)),
              ])),
              CircleAvatar(radius: 20, backgroundColor: colors.surface,
                  child: Icon(AppIcons.forward, size: 22, color: colors.textPrimary)),
            ]),
          ),
        ),
      ),
    );
  }

  Widget _shortcuts(List<_WorkbenchItem> items) => Padding(
    padding: const EdgeInsets.symmetric(horizontal: 16),
    child: LayoutBuilder(builder: (context, box) {
      final columns = box.maxWidth >= MediaQuery.textScalerOf(context).scale(14) * 24 ? 4 : 2;
      return Wrap(runSpacing: 10, children: [
        for (final item in items)
          SizedBox(width: box.maxWidth / columns, child: WeCellSurface(
            key: ValueKey('workbench-${item.key}'), radius: 16, color: Colors.transparent,
            onTap: () => _open(item),
            child: Padding(padding: const EdgeInsets.symmetric(vertical: 4),
              child: Column(children: [
                WeActionIcon(icon: item.icon, title: item.title),
                const SizedBox(height: 8),
                Text(item.title, textAlign: TextAlign.center,
                    style: Theme.of(context).textTheme.labelLarge?.copyWith(color: AppTheme.colors(context).textPrimary)),
              ])),
          )),
      ]);
    }),
  );

  Widget _groupPanel(List<_WorkbenchItem> items,
      AsyncSnapshot<List<MobileDesktopDevice>> devices) {
    final font = MediaQuery.textScalerOf(context).scale(16);
    return WeCellGroup(children: [
      LayoutBuilder(builder: (context, constraints) {
        final width = constraints.maxWidth;
        final columns = (width / (96 + 4 * font)).floor().clamp(1, 3);
        final tile = width / columns;
        return Wrap(children: [
          for (final item in items)
            if (columns > 1 && !item.requiresDesktop && item.title.length * font + 90 <= tile &&
                (item.group == 'tasks' || item.group == 'business') && items.length > 1)
              SizedBox(width: tile, child: _itemCell(item, devices, compact: true))
            else
              SizedBox(width: width, child: _itemCell(item, devices)),
        ]);
      }),
    ]);
  }

  Widget _loadingSurface(String id, String label, Widget layout) {
    final colors = AppTheme.colors(context);
    final reduceMotion = MediaQuery.disableAnimationsOf(context) ||
        MediaQuery.accessibleNavigationOf(context);
    return Semantics(
      container: true,
      liveRegion: true,
      label: label,
      child: ExcludeSemantics(
          child:
              Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Padding(
            padding: const EdgeInsets.fromLTRB(
                DesignTokens.spacingXl, 0, DesignTokens.spacingXl,
                DesignTokens.spacingSm),
            child: Text(label,
                style: Theme.of(context)
                    .textTheme
                    .bodySmall
                    ?.copyWith(color: colors.textSecondary))),
        Skeletonizer(
          key: ValueKey('workbench-$id-skeleton'),
          effect: reduceMotion
              ? SolidColorEffect(color: colors.surfaceHigh)
              : ShimmerEffect(
                  baseColor: colors.surfaceHigh,
                  highlightColor: colors.surface),
          enableSwitchAnimation: false,
          ignorePointers: true,
          child: ExcludeFocus(child: layout),
        ),
      ])),
    );
  }

  Widget _devicePanel(AsyncSnapshot<List<MobileDesktopDevice>> snapshot) {
    if (snapshot.connectionState != ConnectionState.done) {
      return _loadingSurface(
          'devices', '正在读取电脑状态…', WeCellGroup(children: [_deviceCard(null)]));
    }
    if (snapshot.hasError) {
      return WeCellGroup(children: [
        _status(
            '无法确认电脑状态',
            '请检查连接后重试',
            () => setState(() {
                  _devicesFuture = _loadScoped(_repository.loadDesktopDevices);
                }))
      ]);
    }
    final devices = snapshot.data ?? const <MobileDesktopDevice>[];
    if (devices.isEmpty) {
      return WeCellGroup(children: [_status('尚未绑定电脑', '绑定后可在这里查看电脑状态', null)]);
    }
    return WeCellGroup(children: [
      for (var index = 0; index < devices.length; index++) ...[
        if (index > 0)
          const Divider(height: DesignTokens.mobileGeometryDividerThickness),
        _deviceCard(devices[index]),
      ],
    ]);
  }

  Widget _deviceCard(MobileDesktopDevice? device) {
    final colors = AppTheme.colors(context);
    final scheme = Theme.of(context).colorScheme;
    final text = Theme.of(context).textTheme;
    final online = device?.online ?? false;
    final statusColor = online ? scheme.onSecondaryContainer : colors.textSecondary;
    final platform = device?.platform ?? '设备平台';
    final name = device == null ? '电脑名称' : device.label.isNotEmpty ? device.label :
        platform.isEmpty ? '电脑' : '$platform 电脑';
    return MergeSemantics(
      key: ValueKey('workbench-device-${device?.deviceId ?? 'loading'}'),
      child: Padding(
        padding: const EdgeInsets.all(DesignTokens.spacingLg),
        child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Icon(platform.toLowerCase().contains('mac') ? Icons.laptop_mac : Icons.computer_outlined,
              color: colors.textSecondary, size: 26),
          const SizedBox(width: DesignTokens.spacingMd),
          Expanded(child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text(name, maxLines: 2, overflow: TextOverflow.ellipsis,
                style: text.titleSmall?.copyWith(color: colors.textPrimary)),
            const SizedBox(height: DesignTokens.spacingSm),
            Wrap(spacing: 10, runSpacing: 4, crossAxisAlignment: WrapCrossAlignment.center, children: [
              DecoratedBox(
                decoration: BoxDecoration(
                  color: online ? scheme.secondaryContainer : colors.surfaceHigh,
                  borderRadius: BorderRadius.circular(DesignTokens.radiusExtraLarge),
                ),
                child: Padding(padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                  child: Text(device == null ? '连接状态' : online ? '在线' : '离线',
                      style: text.labelSmall?.copyWith(color: statusColor))),
              ),
              if (platform.isNotEmpty) Text(platform, style: text.bodySmall?.copyWith(color: colors.textSecondary)),
            ]),
            const SizedBox(height: DesignTokens.spacingSm),
            Text('最近在线：${device == null ? '正在获取' : _lastSeen(device.lastSeenAt)}',
                style: text.bodySmall?.copyWith(color: colors.textSecondary)),
          ])),
        ]),
      ),
    );
  }

  Widget _status(String title, String subtitle, VoidCallback? retry) =>
      ListTile(
        title: Text(title),
        subtitle: subtitle.isEmpty ? null : Text(subtitle),
        trailing: retry == null
            ? null
            : TextButton(onPressed: retry, child: const Text('重试')),
      );

  Widget _itemCell(
    _WorkbenchItem item,
    AsyncSnapshot<List<MobileDesktopDevice>> devices, {
    bool compact = false,
  }) {
    final hint =
        devices.connectionState != ConnectionState.done || devices.hasError
            ? '电脑状态待确认'
            : (devices.data?.any((device) => device.online) ?? false)
                ? '有电脑在线'
                : '暂无在线电脑';
    return WeCell(
      key: ValueKey('workbench-${item.key}'),
      title: item.title,
      showArrow: !compact,
      subtitle: item.requiresDesktop ? '需要电脑执行 · $hint' : compact ? '' : item.subtitle,
      icon: item.icon,
      iconColor: compact ? AppTheme.textPrimary : AppTheme.brand,
      iconBg: compact ? AppTheme.page : AppTheme.brandContainer,
      onTap: () => _open(item),
      showDivider: false,
    );
  }

  String _nativeBusinessPath(String path, List<MobileNavMenuItem> menu) {
    if (!const [
      '/products',
      '/customers',
      '/orders',
      '/orders/create',
      '/shipment-records'
    ].contains(path)) {
      return path;
    }
    // Desktop core ERP pages use the installed domain facade. Only select it
    // when this account's navigation actually authorizes the same page.
    final facade = '/mod/xcagi-erp-domain-bridge$path';
    return menu.any((entry) => entry.path == facade) ? facade : path;
  }

  ChatScreen _assistant() => ChatScreen(
    repository: _repository, initialMessages: const [],
    conversation: ConversationItem(
      id: PinnedIds.assistant, type: ConversationType.pinnedAssistant,
      title: widget.assistantName, subtitle: '', timestampText: '',
    ),
  );

  void _open(_WorkbenchItem item) {
    final inventory = nativeInventoryModForPath(item.path);
    if (inventory != null) {
      Navigator.of(context).push(MaterialPageRoute(
        builder: (_) => NativeInventoryScreen(
          repository: _repository,
          title: item.title,
          activeModId: inventory,
        ),
      ));
      return;
    }
    final material = nativeMaterialsModForPath(item.path);
    if (material != null) {
      Navigator.of(context).push(MaterialPageRoute(
          builder: (_) => NativeMaterialsScreen(
              repository: _repository,
              title: item.title,
              activeModId: material)));
      return;
    }
    final approval = RegExp(
            r'^/(?:mod/([a-zA-Z0-9_-]+)/)?approval-hub(?:/(workspace|flow-management))?/?$')
        .firstMatch(Uri.tryParse(item.path)?.path ?? '');
    if (approval != null || item.key == 'approval-hub' && item.path.isEmpty) {
      Navigator.of(context).push(MaterialPageRoute(
          builder: (_) => NativeApprovalWorkspace(
                repository: _repository,
                apiBase: approval?[1] == null
                    ? 'api/mobile/v1/approval'
                    : 'api/mod/${approval![1]}',
                initialTab: approval?[2] == 'flow-management' ? 2 : 0,
              )));
      return;
    }
    final orderRoute =
        RegExp(r'^/(?:mod/([a-zA-Z0-9_-]+)/)?orders(/create)?/?$')
            .firstMatch(item.path);
    if (orderRoute != null) {
      final apiBase =
          orderRoute[1] == null ? 'api' : 'api/mod/${orderRoute[1]}';
      Navigator.of(context).push(MaterialPageRoute(
        builder: (_) => orderRoute[2] == null
            ? NativeOrdersScreen(repository: _repository, apiBase: apiBase)
            : NativeOrderFormScreen(repository: _repository, apiBase: apiBase),
      ));
      return;
    }
    final catalog = nativeCatalogRoute(item.path);
    if (catalog != null) {
      Navigator.of(context).push(MaterialPageRoute(
          builder: (_) => NativeCatalogScreen(
              repository: _repository,
              resource: catalog.resource,
              apiBase: catalog.base,
              title: item.title)));
      return;
    }
    final Widget screen;
    switch (item.key) {
      case 'employee-workflow':
      case 'workflow-employee-space':
        screen = EmployeeWorkspaceScreen(
          repository: _repository,
          graphPath: item.employeeGraphPath,
        );
      case 'ai-circle':
        screen = AiCircleScreen(repository: _repository);
      case 'tasks':
        screen = TaskListScreen(repository: _repository);
      case 'photo-files':
        screen = _assistant();
      case 'pair-desktop':
        unawaited(_openScan());
        return;
      default:
        if (item.path.trim().isEmpty) {
          ScaffoldMessenger.of(
            context,
          ).showSnackBar(const SnackBar(content: Text('该应用暂未提供手机入口')));
          return;
        }
        screen = DesktopToolWebViewScreen(
          title: item.title,
          path: item.path,
          api: _repository.client,
        );
    }
    Navigator.of(context).push(MaterialPageRoute(builder: (_) => screen));
  }

  Future<void> _openScan() async {
    await Navigator.of(context).push(
      MaterialPageRoute(builder: (_) => ScanQrScreen(repository: _repository)),
    );
    if (mounted) await _refresh();
  }
}

class _WorkbenchItem {
  const _WorkbenchItem(
    this.key,
    this.title,
    this.group,
    this.icon, {
    this.path = '',
    this.employeeGraphPath,
    this.subtitle = '',
    this.requiresDesktop = false,
  });
  final String key, title, group, path, subtitle;
  final String? employeeGraphPath;
  final IconData icon;
  final bool requiresDesktop;
}

IconData _iconFor(MobileNavMenuItem item) {
  if (item.key == 'ai-ecosystem') return Icons.hub_outlined;
  if (item.icon.contains('print')) return Icons.print_outlined;
  if (item.icon.contains('database')) return Icons.dataset_outlined;
  if (item.key.contains('customer')) return AppIcons.clients;
  if (item.key.contains('order') || item.key.contains('shipment')) {
    return AppIcons.orders;
  }
  if (item.key.contains('product')) return AppIcons.product;
  if (item.key.contains('inventory')) return AppIcons.stock;
  return item.mobileGroup == 'data' ? Icons.folder_open : Icons.apps;
}

String _lastSeen(String raw) {
  if (raw.trim().isEmpty) return '暂无记录';
  final parsed = DateTime.tryParse(raw)?.toLocal();
  if (parsed == null) return raw;
  String two(int value) => value.toString().padLeft(2, '0');
  return '${parsed.year}-${two(parsed.month)}-${two(parsed.day)} ${two(parsed.hour)}:${two(parsed.minute)}';
}
