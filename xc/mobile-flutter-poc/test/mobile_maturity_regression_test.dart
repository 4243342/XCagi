import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_api.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_session_store.dart';
import 'package:xcagi_flutter_poc/src/data/mobile_repository.dart';

void main() {
  late HttpServer server;
  late HttpClient http;
  late MobileApiClient api;
  late List<String> requests;
  late List<String> authHeaders;
  late List<String?> turnIds;

  Future<void> respond(
    HttpRequest request,
    int status,
    Object body, {
    String contentType = 'application/json; charset=utf-8',
  }) async {
    request.response.statusCode = status;
    request.response.headers.set('content-type', contentType);
    request.response.write(body is String ? body : jsonEncode(body));
    await request.response.close();
  }

  Future<void> start({required MobileSessionData session}) async {
    requests = [];
    authHeaders = [];
    turnIds = [];
    server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    http = HttpClient();
    api = MobileApiClient(
      config: MobileApiConfig(baseUrl: 'http://127.0.0.1:${server.port}/'),
      sessionStore: MemoryMobileSessionStore(session),
      httpClient: http,
    );
  }

  tearDown(() async {
    api.dispose();
    http.close(force: true);
    await server.close(force: true);
  });

  test('stream surfaces non-2xx detail message without receipt fallback', () async {
    await start(
      session: const MobileSessionData(allowCredentialBootstrap: false),
    );
    server.listen((request) async {
      requests.add('${request.method} ${request.uri.path}');
      await respond(request, 403, {'detail': 'CSRF token missing'});
    });

    await expectLater(
      api.streamChat('查库存', sessionId: 's1', idempotencyKey: 'turn-403'),
      throwsA(
        isA<MobileApiException>()
            .having((e) => e.message, 'message', 'CSRF token missing')
            .having((e) => e.statusCode, 'status', 403),
      ),
    );
    expect(requests, ['POST /api/ai/chat/stream']);
  });

  test('stream refreshes expired token once and retries identical turn id',
      () async {
    await start(
      session: const MobileSessionData(
        accessToken: 'old-token',
        refreshToken: 'refresh-1',
        sessionId: 's-1',
        allowCredentialBootstrap: false,
      ),
    );
    var streamPosts = 0;
    server.listen((request) async {
      final auth = request.headers.value(HttpHeaders.authorizationHeader) ?? '';
      requests.add('${request.method} ${request.uri.path}');
      if (request.uri.path.endsWith('/auth/refresh')) {
        await respond(request, 200, {
          'success': true,
          'code': 200,
          'data': {'access_token': 'fresh-token', 'refresh_token': 'refresh-2'},
        });
        return;
      }
      final body = jsonDecode(await utf8.decodeStream(request)) as Map;
      final context = (body['context'] as Map?) ?? body;
      turnIds.add('${context['turn_id']}');
      authHeaders.add(auth);
      streamPosts++;
      if (auth != 'Bearer fresh-token') {
        await respond(request, 401, {'detail': 'access token expired'});
        return;
      }
      await respond(
        request,
        200,
        'data: ${jsonEncode({
          'type': 'done',
          'result': {
            'success': true,
            'execution_state': 'completed',
            'turn_id': context['turn_id'],
            'response': '刷新后的真实回复',
          }
        })}\n\n',
        contentType: 'text/event-stream; charset=utf-8',
      );
    });

    final reply = await api.streamChat(
      '继续查询',
      sessionId: 's1',
      idempotencyKey: 'turn-refresh',
    );
    expect(reply, '刷新后的真实回复');
    expect(streamPosts, 2);
    expect(authHeaders, ['Bearer old-token', 'Bearer fresh-token']);
    expect(turnIds, ['turn-refresh', 'turn-refresh']);
  });

  test('SSE error frame keeps real message and does not swallow into receipt read',
      () async {
    await start(
      session: const MobileSessionData(allowCredentialBootstrap: false),
    );
    server.listen((request) async {
      requests.add('${request.method} ${request.uri.path}');
      await respond(
        request,
        200,
        'data: ${jsonEncode({
          'type': 'error',
          'message': '当前账号的模型登录已失效，请重新登录',
          'code': 'MODEL_AUTH_EXPIRED',
        })}\n\n',
        contentType: 'text/event-stream; charset=utf-8',
      );
    });

    await expectLater(
      api.streamChat('你好', sessionId: 's1', idempotencyKey: 'turn-err'),
      throwsA(
        isA<MobileApiException>().having(
          (e) => e.message,
          'message',
          '当前账号的模型登录已失效，请重新登录',
        ),
      ),
    );
    expect(requests, ['POST /api/ai/chat/stream']);
  });

  test('HTTP 5xx HTML error is not replaced by generic pending receipt message',
      () async {
    await start(
      session: const MobileSessionData(allowCredentialBootstrap: false),
    );
    server.listen((request) async {
      requests.add('${request.method} ${request.uri.path}');
      if (request.method == 'POST') {
        await respond(request, 503, '<html>Service Unavailable</html>',
            contentType: 'text/html');
        return;
      }
      await respond(request, 200, {'success': true});
    });

    await expectLater(
      api.streamChat('下单', sessionId: 's1', idempotencyKey: 'turn-503'),
      throwsA(
        isA<MobileApiException>()
            .having((e) => e.statusCode, 'status', 503)
            .having((e) => e.message, 'message', 'HTTP 503'),
      ),
    );
  });

  test('loadInventory uses mobile tenant endpoint and parses paginated items',
      () async {
    await start(
      session: const MobileSessionData(allowCredentialBootstrap: false),
    );
    String? requestedPath;
    server.listen((request) async {
      requestedPath = request.uri.path;
      await respond(request, 200, {
        'success': true,
        'code': 200,
        'message': 'success',
        'data': {
          'items': [
            {
              'id': 7,
              'product_name': '螺丝',
              'title': '螺丝',
              'subtitle': '一号仓 现存 12 盒',
            }
          ],
          'pagination': {'total': 1, 'total_pages': 1},
        },
      });
    });

    final repository = MobileRepository(client: api);
    final items = await repository.loadInventory();
    expect(requestedPath, '/api/mobile/v1/inventory');
    expect(items.single.id, '7');
    expect(items.single.title, '螺丝');
    expect(items.single.subtitle, contains('一号仓'));
  });

  test('resumeOnly recovers persisted assistant reply over unknown turn_receipt',
      () async {
    await start(
      session: const MobileSessionData(allowCredentialBootstrap: false),
    );
    server.listen((request) async {
      requests.add('${request.method} ${request.uri.path}');
      final turnId = request.uri.queryParameters['turn_id'] ?? '';
      final failedTurn = turnId == 't-failed';
      await respond(request, 200, {
        'success': true,
        'messages': [
          {
            'id': 11,
            'role': 'user',
            'content': 'hello',
            'metadata': jsonEncode({'summary': {'turn_id': turnId}})
          },
          {
            'id': 12,
            'role': 'assistant',
            'content': failedTurn ? '当前账号的模型登录已失效，请重新登录。' : '已完成的真实回答',
            'metadata': jsonEncode({
              'summary': {
                'turn_id': turnId,
                'success': !failedTurn,
                'status': failedTurn ? 'blocked' : 'completed',
              }
            })
          },
        ],
        'turn_receipt': {
          'turn_id': turnId,
          'run_id': 'run-1',
          'receipt_kind': 'run',
          'status': 'unknown',
          'requires_reconciliation': true,
          'message': '原任务结果尚未核对，请勿重复提交。',
        }
      });
    });

    await expectLater(
      api.streamChat('hello',
          sessionId: 'conv-1',
          idempotencyKey: 't-failed',
          resumeOnly: true),
      throwsA(isA<MobileApiException>()
          .having((e) => e.errorCode, 'errorCode', 'CHAT_RECEIPT_TERMINAL')
          .having((e) => e.message, 'message', '当前账号的模型登录已失效，请重新登录。')),
    );
    final recovered = await api.streamChat('hello',
        sessionId: 'conv-1', idempotencyKey: 't-ok', resumeOnly: true);
    expect(recovered, '已完成的真实回答');
    expect(requests, hasLength(2));
  });

  test('done receipt success=false blocked is terminal failure not receipt-pending', () {
    final receipt = {
      'success': false,
      'response': '当前账号的模型登录已失效，请重新登录。',
      'message': '当前账号的模型登录已失效，请重新登录。',
      'run_id': 'run_x',
      'execution_state': 'blocked',
      'execution_started': false,
      'retryable': false,
      'requires_reconciliation': false,
      'requires_confirmation': false,
      'needs_user_input': false,
    };
    expect(
      () => chatReceiptText(receipt, 'turn-1', ''),
      throwsA(isA<MobileApiException>()
          .having((e) => e.errorCode, 'errorCode', 'CHAT_RECEIPT_TERMINAL')
          .having((e) => e.message, 'message', contains('当前账号的模型登录已失效'))),
    );
    expect(
      () => chatReceiptText(
          {'success': true, 'execution_state': 'blocked', 'run_id': 'r1'}, 't2', ''),
      throwsA(isA<MobileApiException>()
          .having((e) => e.errorCode, 'errorCode', 'CHAT_RECEIPT_PENDING')),
    );
  });
}
