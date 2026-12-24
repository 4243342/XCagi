part of 'chat_screen.dart';

// 消息发送、流式回复与远端消息同步链路。
abstract class _ChatStateMessaging extends _ChatStateHelpers {
  String _chatRevocationMessage = '账号或连接已变更，请返回会话列表重新打开。';

  Future<void> _loadRemoteMessages() async {
    final repository = _repository;
    if (repository == null || !_chatScopeCurrent) return;
    final epoch = _chatEpoch;
    final generation = _chatGeneration;

    try {
      final remoteMessages = await repository.loadInitialMessages(
        widget.conversation,
      );
      if (!mounted || _chatInvalidated || epoch != _chatEpoch ||
          generation != repository.client.authGeneration) {
        return;
      }
      if (remoteMessages.isNotEmpty && !_sending) {
        setState(() => _messages = remoteMessages);
        _syncFlyerChat();
      }
    } catch (error) {
      if (error is MobileApiException &&
          (error.statusCode == 401 || error.statusCode == 403)) {
        _revokeChatView(statusCode: error.statusCode);
        return;
      }
      // Keep a scoped, read-only cached view on transport failure.
    }
    if (!_chatInvalidated && _chatForeground) {
      if (_messages.any(_hasPendingTurn)) {
        await _resumePendingChatTurnsIfNeeded();
      } else {
        await _resumeInflightRelayIfNeeded();
      }
      _scheduleReceiptRead();
    }
  }

  void _revokeChatView({int? statusCode}) {
    if (!mounted || _chatInvalidated) return;
    if (const bool.fromEnvironment('XCAGI_MOBILE_CHAT_DIAG')) {
      final event = switch (statusCode) {
        401 => 'revoked_401',
        403 => 'revoked_403',
        _ => 'revoked_scope',
      };
      debugPrint('XCAGI_CHAT_DIAG event=$event');
    }
    _chatRevocationMessage = switch (statusCode) {
      401 => '登录凭据已失效，请返回并重新登录。',
      403 => '当前账号无权访问此会话，请返回并核对员工授权。',
      _ => '账号或连接已变更，请返回会话列表重新打开。',
    };
    _streamTokenBatcher.clear();
    _chatInvalidated = true;
    _chatEpoch++;
    _draftTimer?.cancel();
    _receiptTimer?.cancel();
    setState(() {
      _messages.clear();
      _attachments.clear();
      _failedAttachments.clear();
      _recoveredAttachmentNames.clear();
      _sending = false;
      _activeAssistantId = null;
      _lastSentAttachments = const [];
      _attachmentScope = null;
      _nextApproval = null;
      _replyTo = null;
      _activeRelayProgress = null;
      _employeeProfile = null;
      _userAvatarSource = '';
      _userId = 0;
      _controller.clear();
    });
    _syncFlyerChat();
  }

  bool _hasPendingTurn(ChatMessage message) =>
      message.role == ChatRole.assistant && message.turnId.isNotEmpty &&
      const [ChatDeliveryStatus.pending, ChatDeliveryStatus.sending,
        ChatDeliveryStatus.queued].contains(message.status);

  void _scheduleReceiptRead() {
    _receiptTimer?.cancel();
    if (!mounted || !_chatScopeCurrent || !_chatForeground ||
        !_messages.any(_hasPendingTurn)) {
      return;
    }
    _receiptTimer = Timer(const Duration(seconds: 15), () async {
      if (!mounted || !_chatScopeCurrent || !_chatForeground) return;
      if (ModalRoute.of(context)?.isCurrent == true) {
        await _resumePendingChatTurnsIfNeeded();
      }
      _scheduleReceiptRead();
    });
  }

  /// Read only the original turn receipt; never replay an uncertain POST.
  Future<void> _resumePendingChatTurnsIfNeeded() async {
    if (_resumingPendingChat || _sending || _chatInvalidated ||
        !_chatForeground) {
      return;
    }
    _resumingPendingChat = true;
    try {
      final pending = _messages.where(_hasPendingTurn).toList(growable: false);
      for (final message in pending) {
        if (!mounted || _chatInvalidated || !_chatForeground || _sending) break;
        await _readOriginalChatTurn(message);
      }
    } finally {
      _resumingPendingChat = false;
    }
  }

  Future<void> _resumeInflightRelayIfNeeded() async {
    if (_resumeInflightStarted) return;
    if (widget.conversation.type.superTool == null) return;
    final repository = _repository;
    if (repository == null) return;
    _resumeInflightStarted = true;

    final epoch = _chatEpoch;
    final hasInflight = await repository.hasInflightRelay(
      widget.conversation.id,
    );
    if (!mounted || !_chatScopeCurrent || !_chatForeground || _sending ||
        epoch != _chatEpoch || !hasInflight) {
      return;
    }

    final assistantId =
        'assistant-resume-${DateTime.now().microsecondsSinceEpoch}';
    setState(() {
      _sending = true;
      _showToolPanel = false;
      _activeAssistantId = assistantId;
      _stopRequested = false;
      _messages.add(
        ChatMessage(
          id: assistantId,
          conversationId: widget.conversation.id,
          role: ChatRole.assistant,
          body: '',
          timeText: '刚刚',
          hasEmployeeProfile: true,
          status: ChatDeliveryStatus.sending,
        ),
      );
    });
    _syncFlyerChat();

    try {
      final reply = await repository.resumeRelayTask(
        conversationId: widget.conversation.id,
        onToken: (token) {
          if (!mounted) return;
          if (_stopRequested || _activeAssistantId != assistantId) return;
          _queueStreamToken(assistantId, token);
        },
        onStatus: (progress) {
          if (!mounted) return;
          if (_stopRequested || _activeAssistantId != assistantId) return;
          setState(() => _activeRelayProgress = progress);
        },
        isCancelled: () => _stopRequested || _activeAssistantId != assistantId,
      );
      if (!mounted) return;
      if (_stopRequested || _activeAssistantId != assistantId) return;
      if (reply == null) {
        setState(() => _removeMessage(assistantId));
      } else {
        setState(() {
          _replaceMessage(
            assistantId,
            body: reply,
            status: ChatDeliveryStatus.sent,
          );
          _activeRelayProgress = null;
        });
      }
    } catch (error) {
      if (!mounted) return;
      if (_stopRequested || _activeAssistantId != assistantId) return;
      setState(() {
        _replaceMessage(
          assistantId,
          body: '（${mobileErrorText(error)}）',
          status: ChatDeliveryStatus.failed,
        );
        _activeRelayProgress = null;
      });
    } finally {
      _scheduleReceiptRead();
      _streamTokenBatcher.clearFor(assistantId);
      if (mounted && _activeAssistantId == assistantId) {
        setState(() {
          _sending = false;
          _activeAssistantId = null;
          _activeRelayProgress = null;
          _cancellingRelay = false;
        });
      }
    }
  }

  Future<void> _loadUserAvatar() async {
    final repository = _repository;
    if (repository == null) return;

    try {
      final me = await repository.loadMe();
      if (!mounted || !_chatScopeCurrent) return;
      setState(() {
        _userAvatarSource = me.avatarSource;
        _userId = me.user?.id ?? 0;
      });
    } catch (_) {
      if (!mounted || !_chatScopeCurrent) return;
      const fallback = MobileMeData.unknown;
      setState(() {
        _userAvatarSource = fallback.avatarSource;
        _userId = fallback.user?.id ?? 0;
      });
    }
  }

  Future<void> _loadEmployeeProfile() async {
    final ref = _employeeRef;
    final repository = _repository;
    if (ref == null || repository == null) return;

    try {
      final employees = await repository.loadAiEmployees();
      if (!mounted || !_chatScopeCurrent) return;
      setState(() {
        _employeeProfile = _findEmployeeProfile(employees, ref);
      });
    } catch (_) {
      // Keep the Flutter chat surface usable while modInfos refresh fails.
    }
  }

  Future<void> _send([String? overrideText]) async {
    // A tap on Send while the platform IME has an active candidate must not
    // send a stale pre-composition draft or clear the user's input.
    if (overrideText == null &&
        _controller.value.composing.isValid &&
        !_controller.value.composing.isCollapsed) {
      return;
    }
    final text = (overrideText ?? _controller.text).trim();
    if (!_chatScopeCurrent || !_chatForeground) {
      return;
    }
    if (_recoveredAttachmentNames.isNotEmpty) {
      _showMessage('请重新选择或移除上次的附件后再发送');
      return;
    }
    if (text.isEmpty ||
        _sending ||
        _uploading ||
        _failedAttachments.isNotEmpty) {
      return;
    }
    _lastSentAttachments = List.of(_attachments);
    final quoted = _replyTo;
    final approval = _isCoreAssistantChat(widget.conversation) ? _nextApproval : null;
    _replyTo = null;
    final now = DateTime.now().microsecondsSinceEpoch;
    final assistantId = 'assistant-$now';
    final outgoing =
        quoted == null ? text : '引用「${_take(quoted.body, 200)}」\n\n$text';
    final turnId = 'mobile-$now-${Random.secure().nextInt(1 << 32).toRadixString(16)}';
    late List<ChatMessage> recentMessages;
    setState(() {
      _sending = true;
      _nextApproval = null;
      _showToolPanel = false;
      _activeAssistantId = assistantId;
      _stopRequested = false;
      final userMessage = ChatMessage(
        id: 'local-$now',
        conversationId: widget.conversation.id,
        role: ChatRole.user,
        body: text,
        timeText: '刚刚',
        quote: quoted == null ? null : _take(quoted.body, 120),
        turnId: turnId,
      );
      final assistantMessage = ChatMessage(
        id: assistantId,
        conversationId: widget.conversation.id,
        role: ChatRole.assistant,
        body: '',
        timeText: '刚刚',
        hasEmployeeProfile: _employeeProfile != null,
        status: ChatDeliveryStatus.sending,
        turnId: turnId,
      );
      recentMessages = [..._messages, userMessage];
      _messages.addAll([
        userMessage,
        ChatMessage(
          id: assistantMessage.id,
          conversationId: assistantMessage.conversationId,
          role: assistantMessage.role,
          body: assistantMessage.body,
          timeText: '刚刚',
          senderName: assistantMessage.senderName,
          senderAvatarUrl: assistantMessage.senderAvatarUrl,
          hasEmployeeProfile: assistantMessage.hasEmployeeProfile,
          status: assistantMessage.status,
          turnId: assistantMessage.turnId,
        ),
      ]);
    });
    _syncFlyerChat();
    _controller.clear();

    await _streamAssistantReply(
      assistantId: assistantId,
      outgoing: outgoing,
      recentMessages: recentMessages,
      attachments: _lastSentAttachments,
      approval: approval,
      idempotencyKey: turnId,
    );
  }

  Future<void> _streamAssistantReply({
    required String assistantId,
    required String outgoing,
    required List<ChatMessage> recentMessages,
    List<MobileChatAttachment> attachments = const [],
    ({String mode, int generation, String base})? approval,
    String idempotencyKey = '',
    bool resumeOnly = false,
  }) async {
    final repository = _repository;
    if (repository == null) {
      setState(() {
        _replaceMessage(
          assistantId,
          body: '当前离线同步不可用，请连接电脑或稍后重试。',
          status: ChatDeliveryStatus.failed,
        );
        _sending = false;
        _activeAssistantId = null;
      });
      return;
    }

    const diagnostic = bool.fromEnvironment('XCAGI_MOBILE_CHAT_DIAG');
    final watch = Stopwatch();
    if (diagnostic) watch.start();
    var firstTokenSeen = false;
    void trace(String event) {
      if (diagnostic) {
        debugPrint('XCAGI_CHAT_DIAG event=$event elapsed_ms=${watch.elapsedMilliseconds}');
      }
    }

    void traceFirstToken() {
      if (!diagnostic || firstTokenSeen) return;
      firstTokenSeen = true;
      trace('first_token');
    }

    trace(resumeOnly ? 'receipt_resume' : 'send_start');
    try {
      final reply = attachments.isNotEmpty
          ? await repository.streamAttachedMessage(
              conversation: widget.conversation,
              body: outgoing,
              attachments: attachments,
              approval: resumeOnly ? null : approval,
              idempotencyKey: idempotencyKey,
              resumeOnly: resumeOnly,
              recentMessages: recentMessages,
              onToken: (token) {
                if (mounted &&
                    !_stopRequested &&
                    _activeAssistantId == assistantId) {
                  traceFirstToken();
                  _queueStreamToken(assistantId, token);
                }
              })
          : await repository.streamMessage(
              conversation: widget.conversation,
              body: outgoing,
              userId: _userId,
              approval: resumeOnly ? null : approval,
              idempotencyKey: idempotencyKey,
              resumeOnly: resumeOnly,
              cacheUserMessage: !resumeOnly,
              recentMessages: recentMessages,
              onToken: (token) {
                if (!mounted) return;
                if (_stopRequested || _activeAssistantId != assistantId) return;
                traceFirstToken();
                _queueStreamToken(assistantId, token);
              },
              onStatus: (progress) {
                if (!mounted) return;
                if (_stopRequested || _activeAssistantId != assistantId) return;
                setState(() => _activeRelayProgress = progress);
              },
              isCancelled: () =>
                  _stopRequested || _activeAssistantId != assistantId,
            );
      if (!mounted || !_chatScopeCurrent) {
        trace('reply_discarded_scope');
        return;
      }
      if (_stopRequested || _activeAssistantId != assistantId) return;
      trace('reply_returned');
      await repository.removeQueuedMessage(widget.conversation.id, outgoing, idempotencyKey: idempotencyKey);
      if (!mounted || !_chatScopeCurrent || _activeAssistantId != assistantId) return;
      setState(() {
        _replaceMessage(
          assistantId,
          body: reply,
          status: ChatDeliveryStatus.sent,
        );
        _activeRelayProgress = null;
        _attachments.removeWhere(attachments.contains);
      });
    } catch (error) {
      if (!mounted) return;
      if (_stopRequested || _activeAssistantId != assistantId) return;
      if (error is MobileApiException &&
          (error.statusCode == 401 || error.statusCode == 403)) {
        _revokeChatView(statusCode: error.statusCode);
        return;
      }
      if (!_chatScopeCurrent) return;
      final pending = error is MobileApiException && error.errorCode == 'CHAT_RECEIPT_PENDING';
      final offline = !pending && isOfflineError(error);
      trace(pending ? 'receipt_pending' : (offline ? 'transport_offline' : 'reply_failed'));
      final queuedId = offline && !resumeOnly && attachments.isEmpty
          ? await repository.enqueuePendingMessage(
              conversation: widget.conversation,
              body: outgoing,
              idempotencyKey: idempotencyKey,
            )
          : 0;
      if (!mounted || !_chatScopeCurrent || _activeAssistantId != assistantId) return;
      setState(() {
        _replaceMessage(
          assistantId,
          body: queuedId > 0
              ? '网络不可用，原任务结果尚未确认。恢复连接后仅核对原回执，不会自动重复发送。'
              : mobileProductErrorMessage(
                  mobileErrorText(error),
                  '当前离线同步不可用，请连接电脑或稍后重试。',
                ),
          status: queuedId > 0
              ? ChatDeliveryStatus.queued
              : (pending || (resumeOnly && offline))
                  ? ChatDeliveryStatus.pending : ChatDeliveryStatus.failed,
          terminalFailure: error is MobileApiException &&
              error.errorCode == 'CHAT_RECEIPT_TERMINAL',
        );
        _activeRelayProgress = null;
      });
    } finally {
      _scheduleReceiptRead();
      _streamTokenBatcher.clearFor(assistantId);
      if (mounted && _activeAssistantId == assistantId) {
        setState(() {
          _sending = false;
          _activeAssistantId = null;
          _activeRelayProgress = null;
          _cancellingRelay = false;
        });
      }
    }
  }

  void _clearChat() {
    _streamTokenBatcher.clear();
    setState(() {
      _messages.clear();
      _attachments.clear();
      _failedAttachments.clear();
      _recoveredAttachmentNames.clear();
      _lastSentAttachments = const [];
      _nextApproval = null;
      _showToolPanel = false;
      _replyTo = null;
    });
    _syncFlyerChat();
    _controller.clear();
  }

  void _stopChat() {
    final assistantId = _activeAssistantId;
    if (assistantId == null) return;
    _streamTokenBatcher.flushFor(assistantId);
    final progress = _activeRelayProgress;
    setState(() {
      _stopRequested = true;
      _replaceMessage(
        assistantId,
        body: _messages
            .firstWhere(
              (message) => message.id == assistantId,
              orElse: () => ChatMessage(
                id: assistantId,
                conversationId: widget.conversation.id,
                role: ChatRole.assistant,
                body: '',
                timeText: '刚刚',
              ),
            )
            .body,
        status: ChatDeliveryStatus.pending,
      );
      _sending = false;
      _activeAssistantId = null;
      _activeRelayProgress = null;
    });
    if (progress != null && progress.taskId.isNotEmpty) {
      _cancelRelayTask(progress.taskId);
    }
  }

  Future<void> _cancelRelayTask(String taskId) async {
    final repository = _repository;
    if (repository == null || !_chatScopeCurrent || taskId.isEmpty) return;
    setState(() => _cancellingRelay = true);
    try {
      await repository.cancelRelayTask(taskId);
    } catch (_) {
      // 静默失败：本地已经停止展示，远端任务稍后自然完成或超时
    } finally {
      if (mounted) setState(() => _cancellingRelay = false);
    }
  }

  Future<void> _readOriginalChatTurn(ChatMessage message) async {
    if (_sending || !_chatScopeCurrent) return;
    if (message.turnId.isEmpty && widget.conversation.type.superTool == null) {
      setState(() => _replaceMessage(message.id,
          body: '这条历史消息缺少原任务标识，请在任务工作区核对结果，勿重复提交。',
          status: ChatDeliveryStatus.pending));
      return;
    }
    final assistantId = message.id;
    setState(() {
      _replaceMessage(assistantId, body: '正在核对原任务回执…', status: ChatDeliveryStatus.sending);
      _sending = true;
      _showToolPanel = false;
      _activeAssistantId = assistantId;
      _stopRequested = false;
    });
    await _streamAssistantReply(
      assistantId: assistantId,
      outgoing: '',
      recentMessages: const [],
      idempotencyKey: message.turnId,
      resumeOnly: true,
    );
  }

  void _deleteMessageAt(int index) {
    if (!_chatScopeCurrent || index < 0 || index >= _messages.length) return;
    late final ChatMessage removed;
    setState(() {
      removed = _messages[index];
      _messages = [..._messages]..removeAt(index);
      if (_replyTo?.id == removed.id) _replyTo = null;
    });
    _syncFlyerChat();
    _repository
        ?.deleteCachedChatMessage(
          conversationId: widget.conversation.id,
          message: removed,
        )
        .catchError((_) {});
  }
}
