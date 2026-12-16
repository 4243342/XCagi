import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_api.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_models.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_session_store.dart';
import 'package:xcagi_flutter_poc/src/data/mobile_repository.dart';
import 'package:xcagi_flutter_poc/src/data/offline/mobile_offline_store.dart';
import 'package:xcagi_flutter_poc/src/features/chat/chat_screen.dart';
import 'package:xcagi_flutter_poc/src/models/conversation.dart';
import 'package:xcagi_flutter_poc/src/theme/app_theme.dart';

const _base = 'https://example.invalid/';
const _conversation = ConversationItem(
  id: 'pinned:assistant',
  type: ConversationType.pinnedAssistant,
  title: '小C',
  subtitle: '',
  timestampText: '',
);

class _Api extends MobileApiClient {
  _Api()
      : super(
          sessionStore: MemoryMobileSessionStore(
            MobileSessionData.empty.copyWith(
              userId: 1,
              accessToken: 'test-account',
            ),
          ),
        );

  int remainingReads = 0;
  final blockedRead = Completer<String>();
  final sentModes = <String?>[];

  @override
  Future<String> resolveSessionBaseUrl() async {
    if (remainingReads > 0 && --remainingReads == 0) {
      return blockedRead.future;
    }
    return _base;
  }

  @override
  Future<String> streamChat(
    String message, {
    String? sessionId,
    int userId = 0,
    String idempotencyKey = '',
    bool resumeOnly = false,
    ({String mode, int generation, String base})? approval,
    List<Map<String, String>> recentMessages = const [],
    void Function(String token)? onToken,
  }) async {
    expect(sessionId, _conversation.id);
    expect(resumeOnly, isFalse);
    sentModes.add(approval?.mode);
    return '收到';
  }
}

class _Repository extends MobileRepository {
  _Repository(_Api api) : super(client: api);

  @override
  Future<MobileOfflineStore?> openOfflineStore({String? expectedScope}) async =>
      null;

  @override
  Future<List<ChatMessage>> loadInitialMessages(
    ConversationItem conversation,
  ) async =>
      [];

  @override
  Future<MobileMeData> loadMe() async => MobileMeData.adminFallback();
}

Future<_Api> _openApproval(WidgetTester tester) async {
  final api = _Api();
  final repository = _Repository(api);
  addTearDown(api.dispose);
  addTearDown(repository.dispose);
  await tester.pumpWidget(
    MaterialApp(
      theme: AppTheme.light(),
      home: ChatScreen(
        conversation: _conversation,
        initialMessages: const [],
        repository: repository,
      ),
    ),
  );
  await tester.pumpAndSettle();
  await tester.tap(find.byTooltip('下一轮：审批'));
  await tester.pumpAndSettle();
  return api;
}

Future<void> _backgroundAndReturn(WidgetTester tester) async {
  for (final state in [
    AppLifecycleState.inactive,
    AppLifecycleState.hidden,
    AppLifecycleState.paused,
    AppLifecycleState.hidden,
    AppLifecycleState.inactive,
    AppLifecycleState.resumed,
  ]) {
    tester.binding.handleAppLifecycleStateChanged(state);
  }
  await tester.pumpAndSettle();
}

Future<void> _send(WidgetTester tester) async {
  await tester.enterText(find.byType(TextField).last, '测试消息');
  await tester.pump();
  await tester.tap(find.byTooltip('发送'));
  await tester.pumpAndSettle();
}

void main() {
  for (final mode in ['auto', 'full']) {
    final full = mode == 'full';
    final option = full ? '全权限自动（仍受服务端安全约束）' : '自动审批（仍受服务端授权）';

    testWidgets(
      '$mode expires across background while the final connection check is pending',
      (tester) async {
        final api = await _openApproval(tester);
        if (full) {
          await tester.tap(find.text(option));
          await tester.pumpAndSettle();
        }
        // Each scope read resolves the base once. The last read checks the
        // original connection immediately before writing the one-turn choice.
        api.remainingReads = full ? 2 : 3;
        await tester.tap(find.text(full ? '确认' : option));
        await tester.pumpAndSettle();
        expect(api.remainingReads, 0);
        await _backgroundAndReturn(tester);
        api.blockedRead.complete(_base);
        await tester.pumpAndSettle();
        expect(find.byTooltip('下一轮：审批'), findsOneWidget);
        await _send(tester);
        expect(api.sentModes, [null]);
      },
    );

    testWidgets('$mode in foreground applies to exactly one new turn', (
      tester,
    ) async {
      final api = await _openApproval(tester);
      await tester.tap(find.text(option));
      await tester.pumpAndSettle();
      if (full) {
        await tester.tap(find.text('确认'));
        await tester.pumpAndSettle();
      }
      await _send(tester);
      await _send(tester);
      expect(api.sentModes, [mode, null]);
    });
  }

  testWidgets(
    'selection dialog from an earlier foreground cannot grant approval',
    (tester) async {
      final api = await _openApproval(tester);
      await _backgroundAndReturn(tester);
      await tester.tap(find.text('自动审批（仍受服务端授权）'));
      await tester.pumpAndSettle();
      await _send(tester);
      expect(api.sentModes, [null]);
    },
  );
}
