part of 'mobile_api.dart';

Map<String, Object?> _decodeStreamErrorBody(String text) {
  if (text.trim().isEmpty) return <String, Object?>{};
  try {
    return _asObjectMap(jsonDecode(text));
  } on FormatException {
    return <String, Object?>{};
  }
}

class _MobileChatStreamError extends MobileApiException {
  const _MobileChatStreamError({
    required super.message,
    required super.body,
    super.errorCode,
  }) : super(statusCode: 422);
}

class MobileChatAttachment {
  const MobileChatAttachment(
      {required this.uploadId,
      required this.name,
      required this.baseUrl,
      required this.authGeneration,
      required this.conversationId});
  final String uploadId, name, baseUrl, conversationId;
  final int authGeneration;
}

abstract class _ApiChatBase extends _ApiWorkBase {
  _ApiChatBase({
    super.config,
    super.sessionStore,
    super.httpClient,
    super.credentialCipher,
  });

  Future<MobileChatAttachment> uploadChatAttachment({
    required String name,
    required List<int> bytes,
    required String conversationId,
    int? expectedAuthGeneration,
    String? expectedBaseUrl,
  }) async {
    if (bytes.isEmpty || bytes.length > 16 * 1024 * 1024) {
      throw const MobileApiException(
          statusCode: 413, message: '附件须为 1 字节至 16MB', body: {});
    }
    final generation = expectedAuthGeneration ?? _authGeneration;
    final session = await loadSession();
    if (!session.hasAuth) {
      throw const MobileApiException(
          statusCode: 401, message: '请先登录再上传附件', body: {});
    }
    final base = expectedBaseUrl ?? await resolveSessionBaseUrl();
    final boundary = 'xcagi-${DateTime.now().microsecondsSinceEpoch}';
    final safeName = name.replaceAll(RegExp(r'[\r\n"\\]'), '_');
    final payload = <int>[
      ...utf8.encode(
          '--$boundary\r\nContent-Disposition: form-data; name="file"; filename="$safeName"\r\nContent-Type: application/octet-stream\r\n\r\n'),
      ...bytes,
      ...utf8.encode('\r\n--$boundary--\r\n'),
    ];
    final request = await _open(
        'POST', 'api/platform-shell/chat-office-file-upload',
        baseUrl: base);
    final beforeSendBase = await resolveSessionBaseUrl();
    if (generation != _authGeneration || base != beforeSendBase) {
      request.abort();
      throw const MobileApiException(
          statusCode: 409, message: '账号已切换，请重新选择附件', body: {});
    }
    request.headers.set(HttpHeaders.contentTypeHeader,
        'multipart/form-data; boundary=$boundary');
    request.contentLength = payload.length;
    request.add(payload);
    final response = await _readJsonResponse(request);
    final afterUploadBase = await resolveSessionBaseUrl();
    if (generation != _authGeneration || base != afterUploadBase) {
      throw const MobileApiException(
          statusCode: 409, message: '账号或连接已切换，请重新上传附件', body: {});
    }
    final data = _asObjectMap(response['data']);
    final id = data['upload_id']?.toString().trim() ?? '';
    if (response['success'] == false || id.isEmpty) {
      throw MobileApiException(
          statusCode: 422,
          message:
              data['attachment_warning']?.toString() ?? '附件未取得有效凭证，请重新上传可读取的文件',
          body: {});
    }
    return MobileChatAttachment(
        uploadId: id,
        name: name,
        baseUrl: base,
        authGeneration: generation,
        conversationId: conversationId);
  }

  Future<String> streamAttachmentChat(
    String message, {
    required String conversationId,
    required List<MobileChatAttachment> attachments,
    ({String mode, int generation, String base})? approval,
    required String idempotencyKey,
    bool resumeOnly = false,
    List<Map<String, String>> recentMessages = const [],
    void Function(String)? onToken,
  }) async {
    final base = await resolveSessionBaseUrl();
    if (resumeOnly) {
      return _readChatTurn(conversationId, idempotencyKey.trim(), _authGeneration, base);
    }
    if (idempotencyKey.trim().isEmpty ||
        attachments.isEmpty ||
        attachments.length > 4 ||
        attachments.any((a) =>
            a.authGeneration != _authGeneration ||
            a.baseUrl != base ||
            a.conversationId != conversationId)) {
      throw const MobileApiException(
          statusCode: 409, message: '附件与当前账号、连接或会话不一致，请移除后重新上传', body: {});
    }
    return _streamChat(message,
        sessionId: conversationId,
        recentMessages: recentMessages,
        onToken: onToken,
        baseUrl: base,
        idempotencyKey: idempotencyKey,
        resumeOnly: resumeOnly,
        approval: approval,
        attachmentUploadIds:
            attachments.map((a) => a.uploadId).toSet().toList());
  }

  Future<Map<String, Object?>> chat(
    String message, {
    String? sessionId,
    Map<String, Object?> context = const {},
  }) {
    final cleanContext = Map<String, Object?>.of(context)
      ..removeWhere((key, value) => key.trim().isEmpty || value == null);
    return postJson(XcagiMobileEndpoints.aiChat, {
      'message': message,
      'body': message,
      'source': 'pro',
      'mode': 'professional',
      if (sessionId != null && sessionId.trim().isNotEmpty)
        'session_id': sessionId.trim(),
      if (cleanContext.isNotEmpty) 'context': cleanContext,
    });
  }

  Future<String> streamChat(
    String message, {
    String? sessionId,
    int userId = 0,
    String idempotencyKey = '',
    bool resumeOnly = false,
    ({String mode, int generation, String base})? approval,
    List<Map<String, String>> recentMessages = const [],
    void Function(String token)? onToken,
  }) =>
      _streamChat(message,
          sessionId: sessionId,
          userId: userId,
          idempotencyKey: idempotencyKey,
          resumeOnly: resumeOnly,
          approval: approval,
          recentMessages: recentMessages,
          onToken: onToken);

  Future<String> _streamChat(
    String message, {
    String? sessionId,
    int userId = 0,
    List<Map<String, String>> recentMessages = const [],
    void Function(String)? onToken,
    String? baseUrl,
    List<String> attachmentUploadIds = const [],
    ({String mode, int generation, String base})? approval,
    String idempotencyKey = '',
    bool resumeOnly = false,
  }) async {
    final generation = _authGeneration;
    final turnId = idempotencyKey.trim().isEmpty
        ? 'mobile-${DateTime.now().microsecondsSinceEpoch}-${Random.secure().nextInt(1 << 32).toRadixString(16)}'
        : idempotencyKey.trim();
    final context = <String, Object?>{
      'idempotency_key': turnId,
      'turn_id': turnId,
      'conversation_id': sessionId ?? '',
      if (attachmentUploadIds.isNotEmpty)
        'attachment_upload_ids': attachmentUploadIds,
    };
    if (recentMessages.isNotEmpty) {
      context['recent_messages'] = recentMessages;
    }
    final body = <String, Object?>{
      'message': message,
      if (sessionId != null && sessionId.trim().isNotEmpty)
        'session_id': sessionId.trim(),
      'source': 'pro',
      'mode': 'professional',
      if (userId > 0) 'user_id': '$userId',
      if (context.isNotEmpty) 'context': context,
    };

    final streamBase = baseUrl ?? await resolveSessionBaseUrl();
    if (!resumeOnly && approval != null) {
      if (sessionId != 'pinned:assistant' || approval.generation != generation ||
          approval.base != streamBase || !const {'auto', 'full'}.contains(approval.mode)) {
        throw const MobileApiException(statusCode: 409, message: '审批授权范围已变化，请重新选择', body: {});
      }
      context['chat_approval_mode'] = approval.mode;
    }
    if (resumeOnly) {
      return _readChatTurn(sessionId ?? '', turnId, generation, streamBase);
    }
    return _postConversationStream(
      path: XcagiMobileEndpoints.aiChatStream,
      body: body,
      conversationId: sessionId ?? '',
      turnId: turnId,
      generation: generation,
      base: streamBase,
      userId: userId,
      emptyReply: '（无回复）',
      streamError: 'stream error',
      onToken: onToken,
    );
  }

  /// Single mobile conversation transport for host and employee SSE.
  /// Business routing and authorization remain with their existing endpoints.
  /// An interrupted response reads the original turn; it never submits again.
  Future<String> _postConversationStream({
    required String path,
    required Map<String, Object?> body,
    required String conversationId,
    required String turnId,
    required int generation,
    required String base,
    required int userId,
    required String emptyReply,
    required String streamError,
    bool allowTypedLegacyFrames = false,
    void Function(String token)? onToken,
  }) async {
    final bytes = utf8.encode(jsonEncode(body));
    MobileApiException? httpFailure;
    for (var attempt = 0; attempt < 2; attempt++) {
      final request = await _open('POST', path, baseUrl: base);
      await _requireStreamScope(generation, base, request: request);
      request.headers.set(HttpHeaders.acceptHeader, 'text/event-stream');
      if (userId > 0) {
        request.headers.set('X-User-ID', '$userId');
      }
      request.contentLength = bytes.length;
      try {
        request.add(bytes);
        final response = await request.close().timeout(_config.timeout);
        await _requireStreamScope(generation, base);
        final status = response.statusCode;
        if (status < 200 || status >= 300) {
          final text = await utf8.decodeStream(response).timeout(_config.timeout);
          final errBody = _decodeStreamErrorBody(text);
          final failure = MobileApiException(
            statusCode: status,
            message: _errorMessageFromBody(errBody, status),
            body: errBody,
            errorCode: _errorCodeFromBody(errBody),
          );
          if (attempt == 0 && _isRetryableAuthError(failure)) {
            if (await _refreshFhdAccessToken()) {
              await _requireStreamScope(generation, base);
              continue;
            }
          }
          throw failure;
        }

        final buffer = StringBuffer();
        await for (final line
            in response.timeout(_config.timeout).transform(utf8.decoder).transform(const LineSplitter())) {
          await _requireStreamScope(generation, base);
          final trimmed = line.trim();
          if (!trimmed.startsWith('data:')) continue;
          final payload = trimmed.substring('data:'.length).trim();
          if (payload.isEmpty || payload == '[DONE]') continue;

          final json = _asObjectMap(jsonDecode(payload));
          final eventType = json['type']?.toString() ?? '';
          switch (eventType) {
            case 'token':
              final token = json['text']?.toString() ?? '';
              if (token.isNotEmpty) {
                buffer.write(token);
                onToken?.call(token);
              }
              break;
            case 'done':
              final result = json['result'];
              final finalText = chatReceiptText(result, turnId, buffer.toString());
              return finalText.ifEmpty(emptyReply);
            case 'error':
              throw _MobileChatStreamError(
                message: _errorMessageFromBody(json, 200).ifEmpty(streamError),
                body: json,
                errorCode: _errorCodeFromBody(json),
              );
            default:
              // Ordinary chat historically ignores typed control/progress frames.
              // Employee adapters also accept older text/done envelope variants.
              if (eventType.isNotEmpty && !allowTypedLegacyFrames) break;
              final error = json['error']?.toString() ?? '';
              if (error.isNotEmpty) {
                throw _MobileChatStreamError(
                  message: error,
                  body: json,
                  errorCode: _errorCodeFromBody(json),
                );
              }
              final token = json['text']?.toString() ?? '';
              if (token.isNotEmpty) {
                buffer.write(token);
                onToken?.call(token);
              }
              if (json['done'] == true) {
                return chatReceiptText(json, turnId, buffer.toString()).ifEmpty(emptyReply);
              }
          }
        }
      } catch (error) {
        request.abort();
        await _requireStreamScope(generation, base);
        if (error is _MobileChatStreamError) rethrow;
        if (error is MobileApiException) {
          if (error.statusCode >= 400 && error.statusCode < 500) rethrow;
          httpFailure = error;
        }
      }
      break;
    }
    try {
      return await _readChatTurn(conversationId, turnId, generation, base);
    } on MobileApiException catch (receiptError) {
      if (httpFailure != null && receiptError.errorCode == 'CHAT_RECEIPT_PENDING') {
        throw httpFailure;
      }
      rethrow;
    }
  }

  Future<String> _readChatTurn(String conversationId, String turnId,
      int generation, String base, {String? connectionBase, String? tool}) async {
    final scopeBase = connectionBase ?? base;
    await _requireStreamScope(generation, scopeBase);
    Map<String, Object?> receipt = {};
    Map<String, Object?>? persisted;
    if (conversationId.isNotEmpty) {
      try {
        final history = await _sendJsonRequest(method: 'GET',
            path: tool == null ? 'api/conversations/${Uri.encodeComponent(conversationId)}'
                : XcagiMobileEndpoints.superEmployeeMessages(tool),
            query: {'turn_id': turnId, if (tool != null) 'conversation_id': conversationId},
            baseUrl: base, expectedConnectionBase: scopeBase,
            expectedAuthGeneration: generation);
        await _requireStreamScope(generation, scopeBase);
        final data = _asObjectMap(history['data']);
        final candidate = _asObjectMap(history['turn_receipt'] ?? history['active_turn'] ??
            data['turn_receipt'] ?? data['active_turn']);
        if (candidate['turn_id'] == turnId &&
            ((candidate['run_id']?.toString().trim().isNotEmpty ?? false) ||
                (candidate['receipt_kind'] == 'turn' && candidate['durable'] == true))) {
          receipt = candidate;
        }
        if (tool == null) persisted = _persistedTurnAssistant(history, turnId);
      } catch (error) {
        await _requireStreamScope(generation, scopeBase);
        if (error is MobileApiException && [401, 403].contains(error.statusCode)) {
          rethrow;
        }
      }
    }
    if (persisted != null) {
      final text = (persisted['text'] ?? '').toString().trim();
      final summary = persisted['summary'] is Map
          ? Map<String, Object?>.from(persisted['summary'] as Map)
          : const <String, Object?>{};
      if (summary['success'] == false ||
          const ['failed', 'cancelled', 'rejected', 'interrupted'].contains(
            (summary['execution_state'] ?? summary['status'] ?? '').toString(),
          )) {
        throw MobileApiException(
          statusCode: 409,
          errorCode: 'CHAT_RECEIPT_TERMINAL',
          message: text.ifEmpty('原任务未完成。'),
          body: {'turn_id': turnId, 'success': false},
        );
      }
      if (text.isNotEmpty) return text;
    }
    final state = receipt['execution_state'] ?? receipt['status'] ?? 'unknown';
    return chatReceiptText({...receipt, 'execution_state': state}, turnId,
        '原任务已完成，请在任务工作区查看结果。');
  }

  Future<String> streamEmployeeChat({
    required String message,
    required String employeeId,
    required String modId,
    required String conversationId,
    int userId = 0,
    String idempotencyKey = '',
    bool resumeOnly = false,
    void Function(String token)? onToken,
  }) async {
    final generation = _authGeneration;
    final base = await resolveSessionBaseUrl();
    final turnId = idempotencyKey.trim().isEmpty
        ? 'mobile-${DateTime.now().microsecondsSinceEpoch}-${Random.secure().nextInt(1 << 32).toRadixString(16)}'
        : idempotencyKey.trim();
    if (resumeOnly) {
      return _readChatTurn(conversationId, turnId, generation, base);
    }
    final body = <String, Object?>{
      'message': message,
      'conversation_id': conversationId,
      'mod_id': modId,
      'employee_id': employeeId,
      'turn_id': turnId,
      'idempotency_key': turnId,
    };

    return _postConversationStream(
      path: XcagiMobileEndpoints.employeeChatStream(employeeId),
      body: body,
      conversationId: conversationId,
      turnId: turnId,
      generation: generation,
      base: base,
      userId: userId,
      emptyReply: '（员工未回复）',
      streamError: '员工对话流错误',
      allowTypedLegacyFrames: true,
      onToken: onToken,
    );
  }

  Future<MobileEnvelope<List<SuperEmployeeMessage>>> superEmployeeMessages(
    String tool, {
    int limit = 80,
  }) async {
    final json = await getJson(
      XcagiMobileEndpoints.superEmployeeMessages(tool),
      query: {'limit': '$limit'},
    );
    return MobileEnvelope.fromJson(json, parseSuperEmployeeMessages);
  }

  Future<MobileEnvelope<Map<String, Object?>>> postSuperEmployeeMessage(
    String tool,
    String body, {
    String baseUrl = '',
    String conversationId = '',
    String idempotencyKey = '',
  }) async {
    final generation = _authGeneration;
    final scopeBase = await resolveSessionBaseUrl();
    final base = baseUrl.trim().isEmpty ? scopeBase : baseUrl.trim();
    try {
      final json = await _sendJsonRequest(method: 'POST',
      path: XcagiMobileEndpoints.superEmployeeMessages(tool),
      body: {
        'body': body,
        'message': body,
        'context': {'source': 'mobile', 'client_surface': 'mobile',
          if (conversationId.isNotEmpty) 'conversation_id': conversationId,
          if (idempotencyKey.isNotEmpty) ...{
            'turn_id': idempotencyKey, 'idempotency_key': idempotencyKey,
          }},
      },
      baseUrl: base, expectedConnectionBase: scopeBase,
      expectedAuthGeneration: generation);
      return MobileEnvelope.fromJson(json, _asObjectMap);
    } catch (error) {
      await _requireStreamScope(generation, scopeBase);
      if (error is MobileApiException && error.statusCode >= 400 && error.statusCode < 500) {
        rethrow;
      }
      if (conversationId.isEmpty || idempotencyKey.isEmpty) {
        rethrow;
      }
      final reply = await _readChatTurn(conversationId, idempotencyKey, generation, base,
          connectionBase: scopeBase, tool: tool);
      return MobileEnvelope(success: true, message: '', data: {
        'execution_state': 'completed', 'response': reply, 'turn_id': idempotencyKey,
      }, raw: const {});
    }
  }

  Future<String> readSuperEmployeeTurn({required String tool, required String conversationId,
      required String idempotencyKey, required String baseUrl,
      required String expectedConnectionBase}) {
    return _readChatTurn(conversationId, idempotencyKey, _authGeneration, baseUrl,
        connectionBase: expectedConnectionBase, tool: tool);
  }

  /// LAN SSE 流式调用超级员工。逐 token 返回，与 streamChat 同样的 SSE 协议。
  /// 已派发后的断流保留未知回执；只有连接未建立或路由不存在允许切换通道。
  Future<String> streamSuperEmployeeMessage(
    String tool,
    String body, {
    String baseUrl = '',
    String idempotencyKey = '',
    String conversationId = '',
    void Function(String token)? onToken,
    void Function(String status)? onStatus,
    bool Function()? isCancelled,
  }) async {
    final generation = _authGeneration;
    final sessionBase = await resolveSessionBaseUrl();
    final path = XcagiMobileEndpoints.superEmployeeStream(tool);
    final effectiveBaseUrl =
        baseUrl.trim().isEmpty ? sessionBase : baseUrl.trim();
    final bytes = utf8.encode(
      jsonEncode({
        'body': body,
        'message': body,
        'context': {'source': 'mobile', 'client_surface': 'mobile',
          if (conversationId.isNotEmpty) 'conversation_id': conversationId,
          if (idempotencyKey.isNotEmpty) ...{
            'turn_id': idempotencyKey, 'idempotency_key': idempotencyKey,
          }},
      }),
    );
    var observedRunId = '';
    var observing = false;
    final buffer = StringBuffer();
    MobileApiException? httpFailure;
    for (var attempt = 0; attempt < 2; attempt++) {
      final request = await _open('POST', path, baseUrl: effectiveBaseUrl);
      await _requireStreamScope(generation, sessionBase, request: request);
      request.headers.set(HttpHeaders.acceptHeader, 'text/event-stream');
      request.contentLength = bytes.length;
      try {
        request.add(bytes);
        final response = await request.close().timeout(_config.timeout);
        await _requireStreamScope(generation, sessionBase);
        final status = response.statusCode;
        if (status < 200 || status >= 300) {
          final text = await utf8.decodeStream(response).timeout(_config.timeout);
          final errBody = _decodeStreamErrorBody(text);
          final failure = MobileApiException(
            statusCode: status,
            message: _errorMessageFromBody(errBody, status),
            body: errBody,
            errorCode: _errorCodeFromBody(errBody),
          );
          if (attempt == 0 && !observing && observedRunId.isEmpty &&
              _isRetryableAuthError(failure)) {
            if (await _refreshFhdAccessToken()) {
              await _requireStreamScope(generation, sessionBase);
              continue;
            }
          }
          throw failure;
        }

        await for (final line
            in response.timeout(_config.timeout).transform(utf8.decoder).transform(const LineSplitter())) {
          await _requireStreamScope(generation, sessionBase);
          if (isCancelled != null && isCancelled()) {
            throw MobileApiException(statusCode: 409, errorCode: 'CHAT_RECEIPT_PENDING',
                message: '已停止接收回复，请核对原任务状态。',
                body: {'turn_id': idempotencyKey, 'execution_state': 'unknown', 'requires_reconciliation': true});
          }
          final trimmed = line.trim();
          if (!trimmed.startsWith('data:')) continue;
          final payload = trimmed.substring('data:'.length).trim();
          if (payload.isEmpty || payload == '[DONE]') continue;

          final json = _asObjectMap(jsonDecode(payload));
          final eventType = json['type']?.toString() ?? '';
          switch (eventType) {
            case 'token':
              final token = json['text']?.toString() ?? '';
              if (token.isNotEmpty) {
                buffer.write(token);
                onToken?.call(token);
              }
              break;
            case 'status':
              observedRunId = json['run_id']?.toString() ?? observedRunId;
              final status = json['text']?.toString() ?? '';
              if (status.isNotEmpty) {
                onStatus?.call(status);
              }
              break;
            case 'done':
              final result = _asObjectMap(json['result']);
              observedRunId = (result['run_id'] ?? result['agent_run_id'])?.toString() ?? observedRunId;
              if (observedRunId.isNotEmpty && const {
                'queued', 'running', 'waiting_user', 'waiting_approval', 'waiting_input', 'waiting_auth',
              }.contains(result['execution_state']?.toString())) {
                observing = true;
                return await _observeSuperEmployeeRun(tool, observedRunId,
                    conversationId: conversationId, turnId: idempotencyKey,
                    generation: generation, sessionBase: sessionBase, baseUrl: effectiveBaseUrl,
                    onToken: onToken, onStatus: onStatus, isCancelled: isCancelled);
              }
              final finalText = chatReceiptText(result, idempotencyKey, buffer.toString());
              return finalText.ifEmpty('（无回复）');
            case 'error':
              throw _MobileChatStreamError(
                message: _errorMessageFromBody(json, 200).ifEmpty('stream error'),
                body: json,
                errorCode: _errorCodeFromBody(json),
              );
          }
        }
      } catch (error) {
        request.abort();
        await _requireStreamScope(generation, sessionBase);
        if (error is _MobileChatStreamError) rethrow;
        if (observing) rethrow;
        if (error is MobileApiException) {
          if (error.statusCode >= 400 && error.statusCode < 500) rethrow;
          httpFailure = error;
        }
      }
      break;
    }
    if (observedRunId.isNotEmpty) {
      return _observeSuperEmployeeRun(tool, observedRunId,
          conversationId: conversationId, turnId: idempotencyKey,
          generation: generation, sessionBase: sessionBase, baseUrl: effectiveBaseUrl,
          onToken: onToken, onStatus: onStatus, isCancelled: isCancelled);
    }
    try {
      if (conversationId.isNotEmpty && idempotencyKey.isNotEmpty) {
        return await _readChatTurn(conversationId, idempotencyKey, generation, effectiveBaseUrl,
            connectionBase: sessionBase, tool: tool);
      }
    } on MobileApiException catch (receiptError) {
      if (httpFailure != null && receiptError.errorCode == 'CHAT_RECEIPT_PENDING') {
        throw httpFailure;
      }
      rethrow;
    }
    if (httpFailure != null) throw httpFailure;
    throw MobileApiException(statusCode: 409, errorCode: 'CHAT_RECEIPT_PENDING',
        message: '原任务回执待核对，请在任务工作区查看；未重新派发。',
        body: {'turn_id': idempotencyKey, 'execution_state': 'unknown', 'requires_reconciliation': true});
  }

  Future<String> _observeSuperEmployeeRun(String tool, String runId, {
    required String conversationId, required String turnId, required int generation,
    required String sessionBase, required String baseUrl,
    void Function(String)? onToken, void Function(String)? onStatus,
    bool Function()? isCancelled,
  }) async {
    final path = 'api/agent/runs/${Uri.encodeComponent(runId)}';
    final expectedTool = XcagiMobileEndpoints.superEmployeeToolId(tool);
    var cursor = '';
    var stepId = '';
    var requestId = '';
    var callId = '';
    final seen = <String>{};
    MobileApiException pending([String state = 'unknown']) => MobileApiException(
        statusCode: 409, errorCode: 'CHAT_RECEIPT_PENDING',
        message: state == 'unknown' ? '原任务结果待核对，请在任务工作区查看。'
            : '原任务仍在处理，请在任务工作区查看；未重新派发。',
        body: {'run_id': runId, 'turn_id': turnId, 'execution_state': state,
          'requires_reconciliation': state == 'unknown'});
    Future<void> checkScope() async {
      await _requireStreamScope(generation, sessionBase);
      if (isCancelled?.call() == true) throw pending();
    }
    Future<Map<String, Object?>> readRun() async {
      await checkScope();
      final request = await _open('GET', path, baseUrl: baseUrl);
      await _requireStreamScope(generation, sessionBase, request: request);
      final response = await _readJsonResponse(request);
      await checkScope();
      final run = _asObjectMap(response['data']);
      final context = _asObjectMap(_asObjectMap(run['metadata'])['runtime_context']);
      final steps = run['steps'];
      if (run['run_id'] != runId || steps is! List || steps.length != 1 ||
          (turnId.isNotEmpty && context['turn_id'] != turnId) ||
          (conversationId.isNotEmpty && context['conversation_id'] != conversationId)) {
        throw pending();
      }
      final step = _asObjectMap(steps.single);
      final params = _asObjectMap(step['params']);
      final nextStepId = step['step_id']?.toString() ?? '';
      final nextRequestId = params['request_id']?.toString() ?? '';
      if (step['tool_id'] != 'super_employee' || step['action'] != 'execute' ||
          params['tool'] != expectedTool || nextStepId.isEmpty || nextRequestId.isEmpty ||
          (stepId.isNotEmpty && nextStepId != stepId) ||
          (requestId.isNotEmpty && nextRequestId != requestId)) {
        throw pending();
      }
      if (MobileTaskSummary.fromJson(run).resultNeedsReconciliation) throw pending();
      stepId = nextStepId;
      requestId = nextRequestId;
      return run;
    }
    String? finished(Map<String, Object?> run) {
      final state = run['status']?.toString() ?? 'unknown';
      if (!const {'completed', 'failed', 'cancelled', 'rejected', 'timed_out'}.contains(state)) return null;
      final step = _asObjectMap((run['steps'] as List).single);
      final receipt = _asObjectMap(_asObjectMap(step['output'])['external_receipt']);
      final dispatch = _asObjectMap(receipt['dispatch']);
      if ((receipt.isNotEmpty && dispatch['request_id'] != requestId) ||
          (state == 'completed' && (step['status'] != 'completed' || dispatch['status'] != 'completed'))) {
        throw pending();
      }
      if (receipt['stream_events_complete'] == false) onStatus?.call('部分实时输出未保存，已读取原任务的最终回执');
      return chatReceiptText({...receipt, 'run_id': runId,
        'execution_state': state == 'timed_out' ? 'failed' : state,
        'response': _asObjectMap(receipt['assistant_message'])['body'] ?? run['error']}, turnId, '');
    }
    // Only reconnect the existing read stream. This path never submits or approves work.
    for (var connection = 0; connection < 3; connection++) {
      HttpClientRequest? request;
      try {
        final run = await readRun();
        final state = run['status']?.toString() ?? 'unknown';
        final result = finished(run);
        if (result != null) return result;
        if (const {'unknown', 'blocked', 'paused'}.contains(state)) throw pending(state);
        final waitMessage = const {
          'waiting_approval': '等待审批，请在任务工作区确认',
          'waiting_input': '等待补充信息，请在任务工作区查看',
          'waiting_user': '等待处理，请在任务工作区查看',
          'waiting_auth': '等待授权，请在任务工作区查看',
        }[MobileTaskSummary.fromJson(run).presentationStatus];
        if (waitMessage != null) onStatus?.call(waitMessage);
        request = await _open('GET', '$path/events/stream', baseUrl: baseUrl,
            query: {if (cursor.isNotEmpty) 'after_event_id': cursor});
        await _requireStreamScope(generation, sessionBase, request: request);
        request.headers.set(HttpHeaders.acceptHeader, 'text/event-stream');
        final response = await request.close().timeout(_config.timeout);
        await checkScope();
        if (response.statusCode < 200 || response.statusCode >= 300) {
          if (response.statusCode == 401 || response.statusCode == 403) {
            throw MobileApiException(statusCode: response.statusCode,
                errorCode: 'UNAUTHORIZED', message: '原任务的访问授权已失效', body: {});
          }
          throw pending();
        }
        var eventType = '';
        // The existing server closes each observer after 60 seconds, even while awaiting approval.
        await for (final line in response.timeout(const Duration(seconds: 65))
            .transform(utf8.decoder).transform(const LineSplitter())) {
          await checkScope();
          if (line.startsWith('event:')) eventType = line.substring(6).trim();
          if (!line.startsWith('data:')) continue;
          if (eventType == 'stream.closed') break;
          final event = _asObjectMap(jsonDecode(line.substring(5).trim()));
          if (event['run_id'] != runId) throw pending();
          final id = event['event_id']?.toString() ?? '';
          if (id.isEmpty || seen.contains(id)) continue;
          final data = _asObjectMap(event['data']);
          final type = event['event_type'];
          if (type == 'tool.external.token' || type == 'tool.external.status') {
            if (data['tool'] != expectedTool || data['step_id'] != stepId || data['request_id'] != requestId) throw pending();
            if (callId.isEmpty) {
              final current = await readRun();
              final calls = current['tool_calls'];
              if (calls is! List || !calls.any((value) {
                final call = _asObjectMap(value);
                return call['call_id'] == data['call_id'] && call['step_id'] == stepId &&
                    call['tool_id'] == 'super_employee' && call['action'] == 'execute' &&
                    _asObjectMap(call['params'])['request_id'] == requestId;
              })) {
                throw pending();
              }
              callId = data['call_id']?.toString() ?? '';
            }
            if (callId.isEmpty || data['call_id'] != callId) throw pending();
            final text = data['text']?.toString() ?? '';
            if (type == 'tool.external.token') { onToken?.call(text); }
            else { onStatus?.call(text); }
          }
          // A failed call lookup must leave this event available on reconnect.
          seen.add(id);
          cursor = id;
          if (const {'run.completed', 'run.failed', 'run.cancelled', 'run.rejected'}.contains(type)) break;
        }
        final finalText = finished(await readRun());
        if (finalText != null) return finalText;
      } on MobileApiException catch (error) {
        // A missing observer route cannot authorize a second execution POST.
        if (error.statusCode == 404 || error.statusCode == 405) throw pending();
        rethrow;
      } on SocketException {
        await checkScope();
      } on TimeoutException {
        await checkScope();
      } on FormatException {
        throw pending();
      } finally {
        request?.abort();
      }
    }
    throw pending();
  }

  Future<void> _requireStreamScope(int generation, String base,
      {HttpClientRequest? request}) async {
    final currentBase = await resolveSessionBaseUrl();
    if (generation != _authGeneration || base != currentBase) {
      request?.abort();
      throw const MobileApiException(
          statusCode: 409, message: '账号或服务端已切换，请重新发送', body: {});
    }
  }
}

Map<String, Object?>? _persistedTurnAssistant(
    Map<String, Object?> history, String turnId) {
  if (turnId.isEmpty) return null;
  final data = _asObjectMap(history['data']);
  final rawList = history['messages'] is List
      ? history['messages'] as List
      : (data['messages'] is List ? data['messages'] as List : null);
  if (rawList == null) return null;
  for (final item in rawList.reversed) {
    final row = _asObjectMap(item);
    if (row['role']?.toString() != 'assistant') continue;
    var meta = const <String, Object?>{};
    final metaRaw = row['metadata'];
    try {
      if (metaRaw is Map) {
        meta = Map<String, Object?>.from(metaRaw);
      } else if (metaRaw is String && metaRaw.trim().isNotEmpty) {
        meta = Map<String, Object?>.from(jsonDecode(metaRaw) as Map);
      }
    } catch (_) {
      meta = const <String, Object?>{};
    }
    final summary = meta['summary'] is Map
        ? Map<String, Object?>.from(meta['summary'] as Map)
        : <String, Object?>{};
    final rowTurn = (row['turn_id'] ??
            summary['turn_id'] ??
            _asObjectMap(meta['business_harness'])['turn_id'] ??
            meta['idempotency_key'] ??
            '')
        .toString()
        .trim();
    if (rowTurn != turnId) continue;
    final text = (row['content'] ?? row['text'] ?? row['reply'] ?? '').toString().trim();
    if (text.isEmpty) continue;
    return {'text': text, 'summary': summary};
  }
  return null;
}
