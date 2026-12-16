part of 'chat_screen.dart';

// 工具面板、页面导航、语音输入与 git 操作入口。
abstract class _ChatStateActions extends _ChatAttachmentActions {
  Future<void> _openTools() async {
    if (_showToolPanel || !_chatScopeCurrent) return;
    FocusScope.of(context).unfocus();
    setState(() => _showToolPanel = true);
    try {
      final scope = await _currentToolScope();
      if (!mounted) return;
      final duration = AppTheme.motionDuration(context, milliseconds: 220);
      final action = await WoltModalSheet.show<_ChatToolAction>(
        context: context,
        modalTypeBuilder: (context) => MediaQuery.sizeOf(context).width < 600
            ? WoltBottomSheetType(
                transitionDuration: duration,
                reverseTransitionDuration: duration,
              )
            : WoltDialogType(
                transitionDuration: duration,
                reverseTransitionDuration: duration,
              ),
        pageListBuilder: (sheetContext) => [
          WoltModalSheetPage(
            backgroundColor: AppTheme.colors(sheetContext).surface,
            navBarHeight: 64, isTopBarLayerAlwaysVisible: true,
            topBar: Padding(
              padding: const EdgeInsets.fromLTRB(22, 8, 68, 0),
              child: Align(alignment: Alignment.centerLeft,
                  child: Text('聊天工具', style: Theme.of(sheetContext).textTheme.titleMedium)),
            ),
            trailingNavBarWidget: IconButton.filledTonal(
              tooltip: '关闭工具', onPressed: () => Navigator.of(sheetContext).pop(),
              style: IconButton.styleFrom(backgroundColor: AppTheme.colors(sheetContext).page,
                  foregroundColor: AppTheme.colors(sheetContext).textPrimary),
              icon: const Icon(Icons.close_rounded, size: 19),
            ),
            child: _ChatToolCardPanel(actions: [
              for (final action in _toolActions())
                _ChatToolAction(
                  icon: action.icon,
                  title: action.title,
                  onTap: () => Navigator.of(sheetContext).pop(action),
                ),
            ]),
          ),
        ],
      );
      if (!mounted || action == null) return;
      final current = await _currentToolScope();
      if (!mounted) return;
      if (current != scope || !_chatScopeCurrent) {
        _showMessage('账号或连接已切换，请重新打开工具');
        return;
      }
      action.onTap();
    } catch (error) {
      if (mounted) _showMessage('工具暂时不可用：${mobileErrorText(error)}');
    } finally {
      if (mounted) setState(() => _showToolPanel = false);
    }
  }

  Future<Object?> _currentToolScope() async {
    final client = _repository?.client;
    if (client == null) return null;
    final base = await client.resolveSessionBaseUrl();
    final session = await client.loadSession();
    return (
      client,
      client.authGeneration,
      base,
      session.userId,
      session.username,
      session.accountKind,
      session.accessToken,
      session.marketAccessToken,
      session.sessionId,
      session.relayAccountId,
      session.relayTenantId,
      session.relayDesktopId,
      session.relaySessionToken,
      session.serverMode,
      session.fhdHost,
      session.localBaseUrl,
      session.relayBaseUrl
    );
  }

  Future<void> _startVoiceInput() async {
    setState(() => _showToolPanel = false);
    await showVoiceInputSheet(context, onResult: _insertVoiceText);
  }

  void _openProfileOrTools() {
    final fixedKind = FixedPartnerProfileSpec.kindForConversation(
      widget.conversation,
    );
    if (fixedKind != null) {
      Navigator.of(context).push(
        MaterialPageRoute(
          builder: (_) => FixedPartnerProfileScreen(
            kind: fixedKind,
            repositoryConversation: widget.conversation,
            repository: _repository,
          ),
        ),
      );
      return;
    }

    final employee =
        _employeeProfile ?? _employeePlaceholderFromRef(_employeeRef);
    if (employee != null) {
      Navigator.of(context).push(
        MaterialPageRoute(
          builder: (_) => AiEmployeeProfileScreen(
            employee: employee,
            repository: _repository,
          ),
        ),
      );
      return;
    }

    _openTools();
  }

  void _sendTaskDispatch() {
    final task = _controller.text.trim();
    if (task.isEmpty) {
      setState(() => _showToolPanel = false);
      _showMessage('先输入要派发的任务');
      return;
    }
    _send('帮我安排并完成这个任务：$task');
  }

  void _sendAcceptanceFollowUp() {
    _send('回访一下最近一次任务的进度和验收结论。');
  }

  void _sendProblemFix() {
    final task = _controller.text.trim();
    if (task.isEmpty) {
      setState(() => _showToolPanel = false);
      _showMessage('先输入要修复的问题');
      return;
    }
    _send(task.startsWith('修复') ? task : '修复：$task');
  }

  Future<void> _runGitOperation(String branch, String op) async {
    if (_runningGitOp || !_chatScopeCurrent) return;
    final repository = widget.repository;
    if (repository == null) {
      _showMessage('未绑定电脑工具，无法执行 $op');
      return;
    }
    final messageId = 'git-${DateTime.now().microsecondsSinceEpoch}';
    setState(() {
      _runningGitOp = true;
      _showToolPanel = false;
      _messages.add(
        ChatMessage(
          id: messageId,
          conversationId: widget.conversation.id,
          role: ChatRole.assistant,
          body: '执行中…',
          timeText: '刚刚',
          hasEmployeeProfile: _employeeProfile != null,
        ),
      );
    });
    _syncFlyerChat();
    try {
      final result = await repository.runGitOperation(branch: branch, op: op);
      if (!mounted) return;
      _replaceMessageBody(
        messageId,
        result.trim().isEmpty ? '电脑工具已完成任务。' : result,
      );
    } catch (error) {
      if (!mounted) return;
      _replaceMessageBody(messageId, '（${mobileErrorText(error)}）');
    } finally {
      if (mounted) setState(() => _runningGitOp = false);
    }
  }

  List<_ChatToolAction> _toolActions() {
    final isSuperEmployee = widget.conversation.type.superTool != null;
    final activeGitBranches = _activeGitBranches();
    if (isSuperEmployee && activeGitBranches.isNotEmpty) {
      final branch =
          _currentGitBranch(activeGitBranches) ?? activeGitBranches.last;
      return [
        _ChatToolAction(
          icon: Icons.difference,
          title: '查看 diff',
          onTap: () => _openDiffViewer(branch),
        ),
        _ChatToolAction(
          icon: Icons.account_tree,
          title: '分支与审批',
          onTap: () => _openBranchDetail(branch),
        ),
        _ChatToolAction(
          icon: Icons.timeline,
          title: '执行回顾',
          onTap: () => _openTimeline(),
        ),
        ..._sharedToolActions(),
      ];
    }
    if (isSuperEmployee) {
      return [
        _ChatToolAction(
          icon: Icons.timeline,
          title: '执行回顾',
          onTap: () => _openTimeline(),
        ),
        ..._sharedToolActions(),
      ];
    }
    return [
      _ChatToolAction(
        icon: AppIcons.addChat,
        title: '新建对话',
        onTap: _clearChat,
      ),
      _ChatToolAction(
        icon: AppIcons.mic,
        title: '语音输入',
        onTap: _startVoiceInput,
      ),
      ..._sharedToolActions(),
    ];
  }

  void _openDiffViewer(String branch) {
    final repository = _repository;
    if (repository == null) return;
    setState(() => _showToolPanel = false);
    Navigator.of(context).push(
      MaterialPageRoute(
        builder: (_) =>
            DiffViewerScreen(branch: branch, repository: repository),
      ),
    );
  }

  void _openBranchDetail(String branch) {
    final repository = _repository;
    if (repository == null) return;
    setState(() => _showToolPanel = false);
    Navigator.of(context).push(
      MaterialPageRoute(
        builder: (_) =>
            BranchDetailScreen(branch: branch, repository: repository),
      ),
    );
  }

  void _openTimeline() {
    final repository = _repository;
    if (repository == null) return;
    setState(() => _showToolPanel = false);
    final toolLabel = _resolvedTitle;
    final calls = _collectRecentToolCalls();
    Navigator.of(context).push(
      MaterialPageRoute(
        builder: (_) => TimelineScreen(
          repository: repository,
          taskId: '',
          toolLabel: toolLabel,
          initialCalls: calls,
        ),
      ),
    );
  }

  void _openTimelineForMessage(ChatMessage message) {
    final repository = _repository;
    if (repository == null) return;
    final calls = _toolCallsFor(message);
    if (calls.isEmpty) return;
    setState(() => _showToolPanel = false);
    Navigator.of(context).push(
      MaterialPageRoute(
        builder: (_) => TimelineScreen(
          repository: repository,
          taskId: '',
          toolLabel: _resolvedTitle,
          initialCalls: calls,
        ),
      ),
    );
  }

  List<_ChatToolAction> _sharedToolActions() {
    return [
      _ChatToolAction(
          icon: AppIcons.attach,
          title: widget.conversation.type == ConversationType.pinnedAssistant
              ? '添加文件'
              : '文件交给小C',
          onTap: _pickAttachments),
      if (widget.conversation.type == ConversationType.pinnedAssistant)
        _ChatToolAction(
            icon: AppIcons.camera, title: '拍照上传', onTap: _takeAttachmentPhoto),
      _ChatToolAction(
        icon: AppIcons.clients,
        title: '任务派工',
        onTap: _sendTaskDispatch,
      ),
      _ChatToolAction(
        icon: AppIcons.approval,
        title: '验收回访',
        onTap: _sendAcceptanceFollowUp,
      ),
      _ChatToolAction(
        icon: AppIcons.spark,
        title: '问题修复',
        onTap: _sendProblemFix,
      ),
    ];
  }

  Widget? _composerTopContent(List<String> branches, String? branch) {
    final gitBar = _gitActionBar(branches, branch);
    final reply = _replyTo;
    if (gitBar == null &&
        reply == null &&
        _attachments.isEmpty &&
        _failedAttachments.isEmpty &&
        _recoveredAttachmentNames.isEmpty &&
        !_uploading) {
      return null;
    }
    return Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        if (reply != null)
          _ReplyPreviewBar(
            message: reply,
            onCancel: () => setState(() => _replyTo = null),
          ),
        if (gitBar != null) gitBar,
        _attachmentList(),
      ],
    );
  }

  Widget? _gitActionBar(List<String> branches, String? branch) {
    final isSuperEmployee = widget.conversation.type.superTool != null;
    if (!isSuperEmployee || branch == null) return null;
    return _ChatGitActionBar(
      branch: branch,
      branches: branches,
      running: _runningGitOp,
      onSelectBranch: branches.length > 1
          ? () => _showGitBranchPicker(branches: branches, current: branch)
          : null,
      onDiff: () => _runGitOperation(branch, 'git.diff'),
      onMerge: () => _runGitOperation(branch, 'git.merge'),
      onDiscard: () => _runGitOperation(branch, 'git.discard'),
    );
  }

  void _showGitBranchPicker({
    required List<String> branches,
    required String current,
  }) {
    showModalBottomSheet<void>(
      context: context,
      backgroundColor: AppTheme.colors(context).surface,
      builder: (context) {
        final colors = AppTheme.colors(context);
        return SafeArea(
          child: Padding(
            padding: const EdgeInsets.only(bottom: 18),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Padding(
                  padding: const EdgeInsets.fromLTRB(18, 16, 18, 10),
                  child: Text(
                    '选择开发任务分支',
                    style: TextStyle(
                      color: colors.textPrimary,
                      fontSize: 17,
                      height: 1.29,
                      fontWeight: FontWeight.w600,
                      letterSpacing: 0,
                    ),
                  ),
                ),
                Divider(height: 0.5, thickness: 0.5, color: colors.divider),
                for (final branch in branches)
                  ListTile(
                    title: Text(
                      _shortGitBranchLabel(branch),
                      style: TextStyle(color: colors.textPrimary),
                    ),
                    subtitle: Text(
                      branch,
                      style: TextStyle(color: colors.textSecondary),
                    ),
                    trailing: branch == current
                        ? Icon(Icons.check, color: colors.brand)
                        : null,
                    onTap: () {
                      Navigator.of(context).pop();
                      setState(() => _selectedGitBranch = branch);
                    },
                  ),
              ],
            ),
          ),
        );
      },
    );
  }
}
