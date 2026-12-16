import 'dart:async';
import 'dart:math';

import 'package:animations/animations.dart';
import 'package:flutter/material.dart';
import 'package:file_selector/file_selector.dart';
import 'package:image_picker/image_picker.dart';
import 'package:wolt_modal_sheet/wolt_modal_sheet.dart';
import '../../api/mobile_api.dart' show MobileApiException, MobileChatAttachment;
import '../../api/mobile_session_store.dart' show MobileSessionData;
import '../../policy/pinned_ids.dart';
import 'package:flutter/services.dart';
import 'package:flutter_chat_ui/flutter_chat_ui.dart' hide ChatMessage;
import 'package:flutter_chat_core/flutter_chat_core.dart';
import 'chat_stream_frame_batcher.dart';
import 'chat_task_feedback.dart';

import '../../api/mobile_models.dart' show MobileMeData;
import '../../data/ai_employee_profile.dart';
import '../../data/mobile_repository.dart';
import '../../data/mobile_repository_scope.dart';
import '../../data/offline/mobile_offline_store.dart';
import '../../models/conversation.dart';
import '../../policy/mobile_error_policy.dart';
import '../../policy/avatar_policy.dart';
import '../../theme/app_theme.dart';
import '../../theme/app_icons.dart';
import '../../theme/message_avatar_layout.dart';
import '../../widgets/app_avatar.dart';
import '../../widgets/we_ui.dart';
import '../call/voice_call_screen.dart';
import '../contacts/employee_profile_screen.dart';
import '../contacts/fixed_partner_profile_screen.dart';
import '../devtools/branch_detail_screen.dart';
import '../devtools/diff_viewer_screen.dart';
import '../devtools/timeline_screen.dart';
import '../voice/voice_input_sheet.dart';
import '../tasks/task_list_screen.dart';
import '../tasks/native_task_workspace_screen.dart';
import '../../policy/mobile_runtime_policy.dart';

// 按职责拆分为 part 文件：state 状态类分层（helpers/messaging/actions）与各 UI 组件组。
part 'chat_screen_state_helpers.part.dart';
part 'chat_screen_attachments.part.dart';
part 'chat_screen_state_messaging.part.dart';
part 'chat_screen_state_actions.part.dart';
part 'chat_screen_bubble.part.dart';
part 'chat_screen_widgets.part.dart';
part 'chat_screen_composer.part.dart';
part 'chat_screen_employee_tools.part.dart';

// Both account variants use the same canonical life conversation. Do not
// infer the identity from a display name or from a developer employee type.
bool _isCoreAssistantChat(ConversationItem conversation) =>
    conversation.type == ConversationType.pinnedAssistant &&
    conversation.id == PinnedIds.assistant;

class ChatScreen extends StatefulWidget {
  const ChatScreen({
    super.key,
    required this.conversation,
    required this.initialMessages,
    this.repository,
    this.attachmentPicker,
  });

  final ConversationItem conversation;
  final List<ChatMessage> initialMessages;
  final MobileRepository? repository;
  final Future<List<XFile>> Function()? attachmentPicker;

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends _ChatStateActions
    with WidgetsBindingObserver {
  final _draftFocus = FocusNode();

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _messages = [...widget.initialMessages];
    _syncFlyerChat();
    _repository = widget.repository ?? MobileRepositoryScope.maybeRead(context);
    _chatGeneration = _repository?.client.authGeneration ?? 0;
    _controller.addListener(_scheduleChatDraftSave);
    _attachmentSessionSubscription = _repository?.client.sessionChanges
        .listen((_) {
      if (_repository?.client.authGeneration != _chatGeneration) {
        _revokeChatView();
      } else {
        if (mounted && _nextApproval != null) setState(() => _nextApproval = null);
        unawaited(_checkAttachmentScope());
      }
    });
    unawaited(_restoreChatDraft());
    _employeeRef = _parseEmployeeConversationRef(widget.conversation.id);
    _loadRemoteMessages();
    _loadUserAvatar();
    _loadEmployeeProfile();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    final foreground = state == AppLifecycleState.resumed;
    if (_chatForeground == foreground) return;
    // Paint the last received bytes before hiding the screen; later packets
    // remain fenced by the existing lifecycle/receipt recovery policy.
    if (!foreground && mounted && _nextApproval != null) {
      setState(() => _nextApproval = null);
    }
    if (!foreground && mounted && _activeAssistantId != null) {
      _streamTokenBatcher.flushFor(_activeAssistantId!);
    }
    _chatForeground = foreground;
    _chatEpoch++;
    if (!foreground) {
      _receiptTimer?.cancel();
      _persistChatDraftSnapshot();
      // Stop painting stale stream bytes without cancelling server execution.
      final assistantId = _activeAssistantId;
      if (assistantId != null && mounted) {
        _stopRequested = true;
        setState(() {
          final index = _messages.indexWhere((m) => m.id == assistantId);
          if (index >= 0) {
            _replaceMessage(assistantId, body: _messages[index].body,
                status: ChatDeliveryStatus.pending);
          }
          _sending = false;
          _activeAssistantId = null;
        });
        _syncFlyerChat();
      }
    } else if (!_chatInvalidated) {
      _resumeInflightStarted = false;
      unawaited(_loadRemoteMessages());
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _attachmentSessionSubscription?.cancel();
    _draftTimer?.cancel();
    _receiptTimer?.cancel();
    _persistChatDraftSnapshot();
    _controller.removeListener(_scheduleChatDraftSave);
    _streamTokenBatcher.dispose();
    _flyerChatController.dispose();
    _draftFocus.dispose();
    _controller.dispose();
    super.dispose();
  }

  void _openCallOptions() {
    final repository = _repository;
    if (repository == null) {
      _showMessage('通话暂时不可用');
      return;
    }
    showCallOptionsSheet(
      context,
      onVoice: () {
        Navigator.of(context).push(
          MaterialPageRoute<void>(
            builder: (_) => VoiceCallScreen(
              conversation: widget.conversation,
              repository: repository,
              title: _resolvedTitle,
              avatarUrl: _employeeProfile?.avatarUrl,
            ),
          ),
        );
      },
    );
  }

  Widget _buildEmptyChat(BuildContext context) {
    if (!_isCoreAssistantChat(widget.conversation) || _chatInvalidated) {
      return const SizedBox.shrink();
    }
    final colors = AppTheme.colors(context);
    final theme = Theme.of(context).textTheme;
    final motion = AppTheme.motionDuration(context, milliseconds: 320);
    return Center(
      key: const ValueKey('core_assistant_empty'),
      child: SingleChildScrollView(
        keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
        padding: const EdgeInsets.fromLTRB(24, 32, 24, 20),
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 420),
          child: TweenAnimationBuilder<double>(
            duration: motion, curve: Curves.easeOutCubic,
            tween: Tween(begin: motion == Duration.zero ? 1 : 0, end: 1),
            builder: (_, t, child) => Opacity(opacity: t,
                child: Transform.translate(offset: Offset(0, 16 * (1 - t)), child: child)),
            child: Column(mainAxisSize: MainAxisSize.min, children: [
              AssistantPortrait(_resolvedTitle, size: MessageAvatarLayout.emptyStateAvatarSize),
              const SizedBox(height: 32),
              Text('你好，我是$_resolvedTitle', textAlign: TextAlign.center,
                  style: theme.headlineSmall?.copyWith(fontSize: 26, fontWeight: FontWeight.w700)),
              const SizedBox(height: 6),
              Text('有什么需要我做的？', style: theme.bodyLarge?.copyWith(color: colors.textSecondary)),
              ValueListenableBuilder(
                valueListenable: _controller,
                builder: (context, draft, _) => AnimatedSwitcher(
                  duration: AppTheme.motionDuration(context),
                  transitionBuilder: (child, animation) => SizeTransition(
                    sizeFactor: animation, child: FadeTransition(opacity: animation, child: child)),
                  child: draft.text.isNotEmpty || _sending || _uploading || !_chatScopeCurrent
                      ? const SizedBox.shrink()
                      : Padding(
                          padding: const EdgeInsets.only(top: 26),
                          child: Column(children: [
                            for (final (icon, label, prompt) in const [
                              (AppIcons.plan, '安排今天的工作', '帮我按优先级安排今天的工作，待办有：'),
                              (AppIcons.notes, '整理会议纪要', '把下面的会议记录整理成结论、负责人和截止时间：'),
                              (AppIcons.write, '起草一份周报', '根据以下工作内容起草周报，列出进展、问题和下周计划：'),
                            ])
                              Padding(
                                padding: const EdgeInsets.only(bottom: 10),
                                child: WeCellSurface(
                                  radius: 18, color: colors.page,
                                  onTap: () {
                                    if (!_chatScopeCurrent || _controller.text.isNotEmpty) return;
                                    _controller.value = TextEditingValue(
                                      text: prompt, selection: TextSelection.collapsed(offset: prompt.length));
                                    _draftFocus.requestFocus();
                                  },
                                  child: Padding(padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 15),
                                    child: Row(children: [
                                      Icon(icon, color: colors.brand, size: 23, fill: .22),
                                      const SizedBox(width: 13),
                                      Expanded(child: Text(label, style: theme.bodyLarge?.copyWith(fontWeight: FontWeight.w500))),
                                      Icon(Icons.north_west_rounded, color: colors.textSecondary, size: 18),
                                    ])),
                                ),
                              ),
                          ]),
                        ),
                ),
              ),
            ]),
          ),
        ),
      ),
    );
  }

  void _openTaskWorkspace() {
    final repository = _repository;
    if (repository == null || !_chatScopeCurrent) return;
    // Reuse the existing session-scoped task/approval/artifact workspace.
    // It owns authorization and performs all reads and writes.
    Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => TaskListScreen(repository: repository),
      ),
    );
  }

  Future<void> _chooseApprovalMode() async {
    final client = _repository?.client;
    if (client == null) return;
    final epoch = _chatEpoch;
    final generation = client.authGeneration;
    final conversationId = widget.conversation.id;
    bool selectionIsCurrent() => mounted && _chatForeground && !_sending &&
        epoch == _chatEpoch && _chatScopeCurrent &&
        generation == client.authGeneration &&
        widget.conversation.id == conversationId && _isCoreAssistantChat(widget.conversation);
    if (!selectionIsCurrent()) return;
    try {
      final base = await client.resolveSessionBaseUrl();
      if (!selectionIsCurrent()) return;
      final scope = await _currentToolScope();
      if (!mounted || !selectionIsCurrent()) return;
      final mode = await showDialog<String>(context: context, builder: (dialog) => SimpleDialog(
        title: const Text('下一轮审批方式'),
        children: [
          for (final item in const {'manual': '人工确认', 'auto': '自动审批（仍受服务端授权）', 'full': '全权限自动（仍受服务端安全约束）'}.entries)
            SimpleDialogOption(onPressed: () => Navigator.pop(dialog, item.key), child: Text(item.value)),
        ],
      ));
      if (mode == null || !selectionIsCurrent()) return;
      if (scope != await _currentToolScope() || !mounted || !selectionIsCurrent()) return;
      if (mode == 'full') {
        final confirmed = await showDialog<bool>(context: context, builder: (dialog) => AlertDialog(
          title: const Text('确认本轮全权限自动？'),
          content: const Text('可能自动执行获授权的高风险写入。仅本次发送有效，不保存或续用。服务端仍独立核验权限与风险。'),
          actions: [TextButton(onPressed: () => Navigator.pop(dialog, false), child: const Text('取消')),
            TextButton(onPressed: () => Navigator.pop(dialog, true), child: const Text('确认'))],
        ));
        if (confirmed != true || !selectionIsCurrent()) return;
      }
      if (scope != await _currentToolScope() || !selectionIsCurrent()) return;
      if (base != await client.resolveSessionBaseUrl() || !selectionIsCurrent()) return;
      setState(() => _nextApproval = mode == 'manual' ? null : (mode: mode, generation: generation, base: base));
    } catch (_) {
      if (selectionIsCurrent()) _showMessage('未确认当前连接，审批方式未改变');
    }
  }

  Future<void> _openIntelligence() async {
    final repo = _repository;
    if (repo == null || !_chatScopeCurrent) return;
    final client = repo.client;
    final generation = client.authGeneration;
    try {
      final base = await client.resolveSessionBaseUrl();
      final session = await client.loadSession();
      final scope = await _currentToolScope();
      if (!mounted || !_chatScopeCurrent || generation != client.authGeneration ||
          base != await client.resolveSessionBaseUrl()) {
        return;
      }
      final platform = MobileConversationRuntimePolicy.isAdminAccountKind(session.accountKind);
      if (platform && session.userId <= 0) {
        throw StateError('无法确认管理端账号');
      }
      final path = platform
          ? 'api/xcmax/market-proxy/agent/butler/life'
          : 'api/workspace/intelligence';
      Future<Map<String, Object?>> request({String method = 'GET', Map<String, Object?>? body}) async {
        if (!mounted || !_chatScopeCurrent || scope != await _currentToolScope()) {
          throw StateError('账号或连接已切换');
        }
        final raw = await client.workspaceRequest(path, method: method, body: body,
            expectedGeneration: generation, expectedBase: base);
        if (!mounted || !_chatScopeCurrent || scope != await _currentToolScope()) {
          throw StateError('账号或连接已切换');
        }
        if (raw['success'] == false) throw StateError('请求未确认');
        final data = raw['data'];
        return platform && data is Map ? Map<String, Object?>.from(data) : raw;
      }
      final snapshot = await request();
      final owner = snapshot['owner_id'];
      final revision = snapshot['revision'];
      final maxLevel = platform ? 6 : snapshot['entitled_autonomy_level'];
      final level = snapshot['level'];
      final editable = platform || snapshot['editable'] == true;
      if (revision is! int || revision < 0 || maxLevel is! int || maxLevel < 1 || maxLevel > 6 ||
          (!platform && (owner is! String || !(owner.startsWith('tenant:') || owner.startsWith('session:')))) ||
          (level != null && (level is! int || level < 1 || level > 6))) {
        throw StateError('智能等级回执不完整');
      }
      if (!mounted) return;
      const labels = ['辅助智能', '执行智能', '工作智能', '自治智能', '进化智能', '经营智能'];
      final effective = snapshot['effective_autonomy_level'];
      final chosen = await showDialog<int>(context: context, builder: (dialog) => SimpleDialog(
        title: const Text('智能等级'),
        children: [
          Padding(padding: const EdgeInsets.symmetric(horizontal: 24, vertical: 8),
              child: Text('当前选择：${level == null ? '未设置' : 'L$level'}'
                  '\n当前生效：${effective is int ? 'L$effective' : '待核实或未授权'}'
                  '${editable ? '' : '\n当前账号仅可查看'}')),
          for (var i = 1; i <= 6; i++)
            SimpleDialogOption(onPressed: editable && i <= maxLevel ? () => Navigator.pop(dialog, i) : null,
                child: Text('L$i · ${labels[i - 1]}${i > maxLevel ? '（未授权）' : ''}')),
        ],
      ));
      if (chosen == null || !mounted || !_chatScopeCurrent || scope != await _currentToolScope()) return;
      if (!mounted) return;
      final confirmed = await showDialog<bool>(context: context, builder: (dialog) => AlertDialog(
        title: Text('切换至 L$chosen？'),
        content: const Text('以主运行设备返回的授权和实际生效等级为准。'),
        actions: [TextButton(onPressed: () => Navigator.pop(dialog, false), child: const Text('取消')),
          TextButton(onPressed: () => Navigator.pop(dialog, true), child: const Text('确认切换'))],
      ));
      if (confirmed != true || !mounted) return;
      final saved = await request(method: 'PUT', body: {
        'level': chosen, 'expected_revision': revision,
        if (!platform) 'expected_owner_id': owner,
      });
      if (!mounted) return;
      if (saved['level'] != chosen || saved['revision'] != revision + 1 ||
          (!platform && saved['owner_id'] != owner) ||
          (platform && saved['identity_id'] != snapshot['identity_id']) ||
          (!platform && owner is String && owner.startsWith('tenant:') &&
              saved['authorized_autonomy_level'] != chosen)) {
        throw StateError('未取得一致的等级变更回执');
      }
      _showMessage('已核对等级设置 L$chosen；实际生效等级请重新查看。');
    } catch (_) {
      if (mounted && _chatScopeCurrent) _showMessage('等级读取或变更未确认，请重新打开核对。');
    }
  }

  Future<void> _openOriginalTask(ChatMessage message) async {
    final repo = _repository;
    if (repo == null || !_chatScopeCurrent || message.turnId.isEmpty) return;
    final client = repo.client;
    final generation = client.authGeneration;
    try {
      final base = await client.resolveSessionBaseUrl();
      final scope = await _currentToolScope();
      final room = widget.conversation.id;
      Future<Map<String, Object?>> read(String path, {Map<String, String> query = const {}}) async {
        if (!mounted || !_chatScopeCurrent || scope != await _currentToolScope()) throw StateError('账号已变化');
        final result = await client.workspaceRequest(path, query: query, expectedGeneration: generation, expectedBase: base);
        if (!mounted || !_chatScopeCurrent || scope != await _currentToolScope() || result['success'] != true) throw StateError('任务未核实');
        return result;
      }
      final history = await read('api/conversations/${Uri.encodeComponent(room)}', query: {'turn_id': message.turnId});
      final receipt = history['turn_receipt'] ?? history['active_turn'];
      if (history['id'] != room || history['durable'] != true || history['mod_id'] != '' ||
          receipt is! Map || receipt['turn_id'] != message.turnId || receipt['durable'] != true ||
          receipt['receipt_kind'] != 'run') {
        throw StateError('未核实原任务');
      }
      final runId = receipt['run_id'];
      if (runId is! String || !RegExp(r'^[\w.:-]{1,256}$').hasMatch(runId)) throw StateError('原任务编号无效');
      final run = (await read('api/agent/runs/${Uri.encodeComponent(runId)}'))['data'];
      if (run is! Map || run['run_id'] != runId) throw StateError('原执行记录未核实');
      final metadata = run['metadata'];
      final runtime = metadata is Map ? metadata['runtime_context'] : null;
      if (runtime is! Map || (runtime['parent_run_id'] ?? '') != '' || (metadata is Map && metadata['subtask_contract'] != null)) throw StateError('原任务范围未核实');
      final taskId = (runtime['task_id'] ?? runId).toString();
      if (taskId.isEmpty || taskId.length > 160) throw StateError('原任务编号无效');
      final task = (await read('api/mobile/v1/workspace/agent/tasks/${Uri.encodeComponent(taskId)}'))['data'];
      // Never route an older reply to controls for a newer attempt.
      if (task is! Map || task['task_id'] != taskId ||
          (task['conversation_id'] != null && task['conversation_id'] != '' && task['conversation_id'] != room) ||
          task['active_run_id'] != runId) {
        throw StateError('原任务和执行记录不一致');
      }
      if (!mounted || !_chatScopeCurrent) return;
      await Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => NativeTaskWorkspaceScreen(
          taskId: taskId, repository: repo, activeModId: '')));
    } catch (_) {
      if (mounted && _chatScopeCurrent) _showMessage('未核实到本轮关联任务；可在任务工作区查看。');
    }
  }

  Widget _buildFlyerTextMessage(
    BuildContext context,
    TextMessage message,
    int index, {
    required bool isSentByMe,
    MessageGroupStatus? groupStatus,
  }) {
    final originalIndex = _messages.indexWhere((item) => item.id == message.id);
    if (originalIndex < 0) return const SizedBox.shrink();
    final original = _messages[originalIndex];
    final isActiveRelay = _sending &&
        _activeAssistantId == original.id &&
        _activeRelayProgress != null;
    final toolCalls = _toolCallsFor(original);
    return MessageBubble(
      message: original,
      conversation: widget.conversation,
      showAvatar: _showAvatarAt(originalIndex),
      userAvatarUrl: _userAvatarSource,
      aiAvatarUrl: _employeeProfile?.avatarUrl,
      aiContentDescription: _resolvedTitle,
      hasEmployeeProfile: _employeeProfile != null,
      relayProgress: isActiveRelay ? _activeRelayProgress : null,
      cancellingRelay: _cancellingRelay,
      onCancelRelay: _cancellingRelay ? null : () => _stopChat(),
      onReply: () {
        if (!mounted || !_chatScopeCurrent) return;
        setState(() => _replyTo = original);
        _draftFocus.requestFocus();
      },
      onDelete: () => _deleteMessageAt(originalIndex),
      onResend:
          [ChatDeliveryStatus.failed, ChatDeliveryStatus.pending].contains(original.status) ? () => _readOriginalChatTurn(original) : null,
      feedback: _repository != null && original.role == ChatRole.assistant &&
              original.turnId.isNotEmpty &&
              const {ConversationType.pinnedAssistant, ConversationType.aiTask}.contains(widget.conversation.type)
          ? ChatTaskFeedback(
              key: ValueKey((_chatEpoch, _chatGeneration, widget.conversation.id, original.turnId)),
              status: original.status,
              resolve: () async {
                final repo = _repository;
                final epoch = _chatEpoch;
                if (repo == null || !_chatScopeCurrent) return null;
                final target = await repo.chatFeedbackTarget(widget.conversation, original.turnId,
                    pendingOnly: !_hasPendingTurn(original));
                if (!mounted || !_chatScopeCurrent || epoch != _chatEpoch || target == null) return null;
                return ChatFeedbackAction(
                    submit: target.acceptsFeedback ? (message) => repo.sendChatFeedback(target, message) : null,
                    readReceipt: target.pendingRequestId == null ? null : () => repo.readChatFeedbackReceipt(target),
                  );
              },
            )
          : null,
      onOpenOriginalTask: _isCoreAssistantChat(widget.conversation) &&
              original.role == ChatRole.assistant && original.turnId.isNotEmpty &&
              _repository != null && _chatScopeCurrent
          ? () => _openOriginalTask(original)
          : null,
      toolCalls: toolCalls,
      onShowTimeline:
          toolCalls.isEmpty ? null : () => _openTimelineForMessage(original),
    );
  }

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final activeGitBranches = _activeGitBranches();
    final activeGitBranch = _currentGitBranch(activeGitBranches);
    final coreAssistant = _isCoreAssistantChat(widget.conversation);
    final canConfigure = coreAssistant && _repository != null && _chatScopeCurrent && !_sending;
    return Scaffold(
      backgroundColor: coreAssistant ? colors.surface : colors.page,
      body: SafeArea(
        bottom: false,
        child: Column(
          children: [
            WeTopBar(
              title: _resolvedTitle,
              height: 48,
              showBack: true,
              onBack: () => Navigator.of(context).maybePop(),
              actions: [
                if (coreAssistant && _repository != null)
                  IconButton(
                    onPressed: _chatScopeCurrent ? _openTaskWorkspace : null,
                    icon: const Icon(Icons.work_outline, size: 22),
                    tooltip: '任务工作区',
                    color: colors.textPrimary,
                  ),
                IconButton(
                  onPressed: _chatScopeCurrent ? _openCallOptions : null,
                  icon: const Icon(AppIcons.video, size: 22),
                  tooltip: '通话',
                  color: colors.textPrimary,
                ),
                IconButton(
                  onPressed: _chatScopeCurrent ? _openProfileOrTools : null,
                  icon: const Icon(AppIcons.more, size: 22),
                  tooltip: '更多',
                  color: colors.textPrimary,
                ),
              ],
            ),
            Expanded(
              child: Chat(
                chatController: _flyerChatController,
                currentUserId: _flyerMeId,
                resolveUser: _resolveFlyerUser,
                backgroundColor: Colors.transparent,
                // 发送仍走现有链路：输入区由外层 Column 提供。
                onMessageSend: (_) {},
                builders: Builders(
                  textMessageBuilder: _buildFlyerTextMessage,
                  emptyChatListBuilder: _buildEmptyChat,
                  // 助手短对话从顶部读起，普通会话沿用底部排列。
                  chatAnimatedListBuilder: (context, itemBuilder) =>
                      ChatAnimatedList(
                        itemBuilder: itemBuilder,
                        reversed: !coreAssistant,
                        handleSafeArea: false,
                        bottomPadding: 8,
                      ),
                  // 输入区由外层 Column 提供，Chat 只负责消息列表。
                  composerBuilder: (context) => const SizedBox.shrink(),
                ),
              ),
            ),
            if (_chatInvalidated)
              SafeArea(
                top: false,
                child: Padding(
                  padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Text(_chatRevocationMessage, textAlign: TextAlign.center),
                      TextButton(
                        onPressed: () => Navigator.of(context).maybePop(),
                        child: const Text('返回会话列表'),
                      ),
                    ],
                  ),
                ),
              )
            else
              _Composer(
              coreAssistant: coreAssistant,
              onApproval: canConfigure ? _chooseApprovalMode : null,
              approvalLabel: _nextApproval?.mode == 'full' ? '全自动' : _nextApproval?.mode == 'auto' ? '自动' : '审批',
              onIntelligence: canConfigure ? _openIntelligence : null,
              controller: _controller,
              focusNode: _draftFocus,
              onSend:
                  _uploading || _failedAttachments.isNotEmpty
                      ? null : _send,
              onStop: _stopChat,
              busy: _sending,
              topContent: _composerTopContent(
                activeGitBranches,
                activeGitBranch,
              ),
              showTools: _showToolPanel,
              onToggleTools: _openTools,
              onVoice: _startVoiceInput,
            ),
          ],
        ),
      ),
    );
  }
}
