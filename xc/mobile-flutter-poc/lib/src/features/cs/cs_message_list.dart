import 'package:flutter/material.dart';

Widget buildCsMessageList({
  required bool loading,
  required Color color,
  required Widget empty,
  required ScrollController controller,
  required int count,
  required IndexedWidgetBuilder itemBuilder,
}) {
  if (loading) return Center(child: CircularProgressIndicator(color: color));
  if (count == 0) return empty;
  return ListView.separated(
    controller: controller,
    padding: const EdgeInsets.fromLTRB(14, 12, 14, 16),
    itemCount: count,
    separatorBuilder: (_, __) => const SizedBox(height: 7),
    itemBuilder: itemBuilder,
  );
}

void scrollCsToBottom(ScrollController controller) {
  WidgetsBinding.instance.addPostFrameCallback((_) {
    if (!controller.hasClients) return;
    controller.animateTo(
      controller.position.maxScrollExtent,
      duration: const Duration(milliseconds: 220),
      curve: Curves.easeOut,
    );
  });
}

void showCsSnack(BuildContext context, String message) {
  ScaffoldMessenger.of(context).showSnackBar(
    SnackBar(content: Text(message), behavior: SnackBarBehavior.floating),
  );
}
