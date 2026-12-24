import 'dart:async';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:flutter_chat_core/flutter_chat_core.dart';
import 'package:flutter_chat_ui/flutter_chat_ui.dart';

void main() {
  for (final reversed in [true, false]) {
    testWidgets(
        'versioned Flyer item ids with microtask-coalesced sync avoid framework '
        'lifecycle assertions (reversed=$reversed)', (tester) async {
      tester.view.physicalSize = const Size(400, 800);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);

      final controller = InMemoryChatController();
      await tester.pumpWidget(MaterialApp(
        home: SizedBox(
          height: 700,
          child: Chat(
            chatController: controller,
            currentUserId: 'me',
            resolveUser: (id) async => User(id: id, name: id),
            builders: Builders(
              textMessageBuilder: (context, message, index,
                      {MessageGroupStatus? groupStatus,
                      required bool isSentByMe}) =>
                  Text(message.text),
              chatAnimatedListBuilder: (context, itemBuilder) =>
                  ChatAnimatedList(
                      itemBuilder: itemBuilder,
                      reversed: reversed,
                      handleSafeArea: false,
                      bottomPadding: 8),
              composerBuilder: (context) => const SizedBox.shrink(),
            ),
          ),
        ),
      ));

      final base = DateTime.fromMillisecondsSinceEpoch(1798109220000);
      final snapshot = <TextMessage>[];
      for (var step = 0; step < 12; step++) {
        snapshot.clear();
        for (var i = 0; i < 3; i++) {
          snapshot.add(TextMessage(
              id: 'u$i',
              authorId: 'me',
              createdAt: base.add(Duration(seconds: i)),
              text: 'msg $i'));
          final body = step % 2 == 0
              ? '正在核对原任务回执…'
              : '当前账号的模型登录已失效，请重新登录。';
          snapshot.add(TextMessage(
            id: 'a$i#s$step#${body.hashCode}',
            authorId: 'ai',
            createdAt: base.add(Duration(seconds: i + 3)),
            text: body,
          ));
        }
        unawaited(controller.setMessages(List.of(snapshot)));
        unawaited(controller.setMessages(List.of(snapshot)));
        await tester.pump(const Duration(milliseconds: 20));
        expect(tester.takeException(), isNull);
      }
      for (var i = 0; i < 20; i++) {
        await tester.pump(const Duration(milliseconds: 50));
      }
      expect(tester.takeException(), isNull);
      expect(controller.messages, hasLength(6));
      expect(find.text('当前账号的模型登录已失效，请重新登录。'), findsNWidgets(3));
    });
  }
}
