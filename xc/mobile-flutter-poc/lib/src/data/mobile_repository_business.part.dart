part of 'mobile_repository.dart';

abstract class _RepoBusinessBase extends _RepoServicesBase {
  _RepoBusinessBase({
    super.client,
    super.imWebSocket,
  });

  Stream<void> get worklistScopeChanges => _client.sessionChanges
      .map((session) => (_client.authGeneration, session.userId, session.serverMode,
          session.fhdHost, session.localBaseUrl))
      .distinct()
      .skip(1)
      .map((_) {});

  Future<List<BusinessListItem>> loadCustomers() async => (await loadCustomersPage()).items;

  Future<BusinessListPage> loadCustomersPage({int page = 1}) async {
    final response = await _client.customers(page: page);
    if (!response.success) {
      throw MobileRepositoryException(response.message.ifEmpty('客户加载失败'));
    }
    return BusinessListPage.fromData(response.data, _businessItemsFromData(response.data));
  }

  Future<List<BusinessListItem>> loadShipments() async => (await loadShipmentsPage()).items;

  Future<BusinessListPage> loadShipmentsPage({int page = 1}) async {
    final response = await _client.shipments(page: page);
    if (!response.success) {
      throw MobileRepositoryException(response.message.ifEmpty('发货加载失败'));
    }
    return BusinessListPage.fromData(response.data, _businessItemsFromData(response.data));
  }

  Future<List<BusinessListItem>> loadInventory() async => (await loadInventoryPage()).items;

  Future<BusinessListPage> loadInventoryPage({int page = 1}) async {
    final response = await _client.inventoryItems(page: page);
    if (!response.success) {
      throw MobileRepositoryException(response.message.ifEmpty('库存加载失败'));
    }
    return BusinessListPage.fromData(response.data, _businessItemsFromData(response.data));
  }

  Future<List<BusinessListItem>> loadBridgeRequests({
    String? status, String? requestType,
  }) async => (await loadBridgeRequestsPage(status: status, requestType: requestType)).items;

  Future<BusinessListPage> loadBridgeRequestsPage({
    int page = 1,
    String? status,
    String? requestType,
  }) async {
    final response = await _client.bridgeRequests(
      page: page,
      status: status,
      requestType: requestType,
    );
    if (!response.success) {
      throw MobileRepositoryException(
        response.message.ifEmpty('移动端服务桥接请求列表加载失败'),
      );
    }
    return BusinessListPage.fromData(response.data, _bridgeItemsFromData(response.data));
  }

  Future<void> respondBridgeRequest({
    required int id,
    required String response,
    String respondedBy = 'android',
  }) async {
    final text = response.trim();
    if (id <= 0) {
      throw const MobileRepositoryException('请先选择工单');
    }
    if (text.isEmpty) {
      throw const MobileRepositoryException('回复不能为空');
    }
    final result = await _client.bridgeRespond(
      id: id,
      response: text,
      respondedBy: respondedBy,
    );
    if (!result.success) {
      throw MobileRepositoryException(result.message.ifEmpty('回复失败'));
    }
  }

  Future<String> loadFinanceSummary() async {
    final body = await _client.financeSummary();
    return body.toString();
  }

}
