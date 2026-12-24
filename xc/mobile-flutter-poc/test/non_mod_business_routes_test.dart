import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_api.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_session_store.dart';
import 'package:xcagi_flutter_poc/src/data/mobile_repository.dart';
import 'package:xcagi_flutter_poc/src/features/business/native_catalog_screen.dart';
import 'package:xcagi_flutter_poc/src/features/business/native_orders_screen.dart';

void main() {
  testWidgets('non-Mod shipment catalog skips /units and loads without unit gate',
      (tester) async {
    final client = _NonModBusinessApi();
    final repo = MobileRepository(client: client);
    addTearDown(() async {
      await repo.dispose();
      client.dispose();
    });
    await tester.pumpWidget(MaterialApp(
        home: NativeCatalogScreen(
            repository: repo,
            resource: 'shipment-records',
            apiBase: 'api',
            title: '发货单')));
    await tester.pumpAndSettle();

    expect(client.paths.where((p) => p.endsWith('/units')), isEmpty);
    final recCalls = client.calls
        .where((c) =>
            c.path == 'api/mobile/v1/workspace/shipment/shipment-records/records')
        .toList();
    expect(recCalls, isNotEmpty);
    expect(recCalls.first.query.containsKey('unit_name'), isFalse);
    expect(tester.takeException(), isNull);
  });

  testWidgets('non-Mod orders list uses mobile shipment records endpoint',
      (tester) async {
    final client = _NonModBusinessApi();
    final repo = MobileRepository(client: client);
    addTearDown(() async {
      await repo.dispose();
      client.dispose();
    });
    await tester.pumpWidget(MaterialApp(
        home: NativeOrdersScreen(repository: repo, apiBase: 'api')));
    await tester.pumpAndSettle();

    expect(
        client.paths,
        contains('api/mobile/v1/workspace/shipment/shipment-records/records'));
    expect(client.paths.where((p) => p.startsWith('api/orders')), isEmpty);
    expect(find.text('ORD-NONMOD-1'), findsWidgets);
    expect(tester.takeException(), isNull);
  });
}

class _NonModBusinessApi extends MobileApiClient {
  _NonModBusinessApi()
      : super(
            sessionStore: MemoryMobileSessionStore(MobileSessionData.empty
                .copyWith(userId: 1, accessToken: 'tok')));
  final paths = <String>[];
  final calls = <({String path, Map<String, String> query})>[];

  @override
  Future<Map<String, Object?>> workspaceRequest(String path,
      {String method = 'GET',
      Map<String, String> query = const {},
      Map<String, Object?>? body,
      required int expectedGeneration,
      required String expectedBase,
      String activeModId = ''}) async {
    paths.add(path);
    calls.add((path: path, query: query));
    expect(activeModId, isEmpty);
    if (path.endsWith('/shipment/shipment-records/records')) {
      return {
        'success': true,
        'data': [
          {
            'id': 9,
            'order_number': 'ORD-NONMOD-1',
            'customer_name': '客户甲',
            'purchase_unit': '客户甲',
            'unit_name': '客户甲',
            'product_name': 'QA测试产品A',
            'status': 'pending',
          }
        ],
      };
    }
    if (path == 'api/mobile/v1/workspace/templates') {
      return {'success': true, 'templates': const []};
    }
    if (path.endsWith('/next_number')) {
      return {'success': true, 'data': {'order_number': 'NEW-1'}};
    }
    if (path.endsWith('/products/list')) {
      return {'success': true, 'data': const []};
    }
    return {'success': true, 'data': const {}};
  }
}
