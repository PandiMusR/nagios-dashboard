from .common import COHORT, MAX_FILE, ReleaseError


PR2_COMMIT = '8c4b2e2d8ee289d658935f998f12498ed83d51e0'
PR2_ARTIFACT = 'ff73d618877f117fd1bbe0ee90d5bb5a5b3fc254a1c6175d31ec6a42fbe59b97'
PR2_BASELINE = {
    'blueprints/api.py': ('12dd5d8f32f50bd9674205158e721df250fbc23016564bdff36775b228050809', 39123),
    'blueprints/global_settings.py': ('928fd4ebcdfe9bac7d1e7ddf7037dc6af2dd8f9bea011ad12ab7b700250ad000', 17169),
    'blueprints/host_manager.py': ('00058c029d01815f02d0924f41f5ee232d9777b6149471946eb5595627bf9345', 31979),
    'blueprints/servers.py': ('eb7ba75cde2affdb0e987067929e95a2c6322b5e6dff0720a5f9067dc90c12fa', 31572),
    'services/host_config.py': ('500662183f7ee7f737da330bdcd60fb97a1aa66fe8f57464ae0a54b97680486a', 3688),
}

TOPOLOGY_NAME = 'pr4-topology'
TOPOLOGY_COMMIT = '5d5fda70a155e369467d917e900ada0f3fb3b008'
TOPOLOGY_VENDOR = 'static/vendor/vis-network-10.1.5/vis-network.min.js'
TOPOLOGY_EXISTING = (
    'app.py',
    'blueprints/users.py',
    'services/poller_db.py',
    'templates/base.html',
    'templates/users.html',
)
TOPOLOGY_NEW = (
    'blueprints/topology.py',
    'services/topology.py',
    'services/topology_write.py',
    'static/css/topology.css',
    'static/js/topology.js',
    'static/vendor/vis-network-10.1.5/LICENSE-APACHE-2.0',
    'static/vendor/vis-network-10.1.5/LICENSE-MIT',
    TOPOLOGY_VENDOR,
    'templates/topology.html',
)
TOPOLOGY_FILES = tuple(sorted(TOPOLOGY_EXISTING + TOPOLOGY_NEW))


TOPOLOGY_ARTIFACT = '1eb166a92171c75fd48d6cf6eda2e833e47dc3400c3550e29af81981ac164413'
SIDEBAR_ARTIFACT = 'e266fabcf1953e2d2f8acd936db0b608b9b4ed65b18c447c977997742dcea577'
SIDEBAR_NAME = 'sidebar-navigation'
SIDEBAR_COMMIT = '65913d859f98ed2b0050b526b702238d686f0d7e'
SIDEBAR_BEFORE = {
    'blueprints/monitoring_settings.py': ('97e2f7b7b92580587d779ebe4419c7f0ab6d6590fdc8138cfbcee571fd60d215', 16745),
    'services/navigation_visibility.py': None,
    'static/css/base.css': ('696fda90c7eebb699d98f5e40fccf33302e169a1e9e7c8670400bd5aabd238c4', 27248),
    'static/css/monitoring_settings.css': ('e7b0fa002bb3f230769c35ad039c86031cf751f9ef58e1e88fac82ec2026cba2', 20885),
    'static/js/app.js': ('f18d85a8a51600fedef715bc0d39166bbfe8cdcfd96306985ea223ab98c812f4', 9558),
    'static/js/monitoring_settings.js': ('92575705185706483527c0f4091ee10f42c60847b732f2d2d3d005c37c49da98', 2585),
    'templates/base.html': ('171a83cd6ae7ba85e1086997a80d3f95f4ea7960a072210a287edf25ea28de1d', 11759),
    'templates/monitoring_settings.html': ('87dab70079cd4654949f0637e066b67380243b8ea4922ba067c65da61572d9d2', 26476),
}
SIDEBAR_TOPOLOGY_BASELINE = {
    'app.py': ('aa911a2ad72690c3bbc8e2d5f5d9553918ef36458a876d7bc74256907a4fd779', 3410),
    'blueprints/topology.py': ('7063f814c6c8f82d96ba1ca94c9948f06ac5ad724d7724058929f4ae216192ed', 7101),
    'blueprints/users.py': ('d2cd8e2b44bf9abd779c5b5d6629163f14bd81d4e9c4c8d40b9a27fa843a0e78', 11117),
    'services/poller_db.py': ('0883468d99de71747563ff924b2e5cd55987bc8fe47bc34daf2b40d49bebe164', 15807),
    'services/topology.py': ('cd3eb03d9318a1cab155ff9a31d658522e9667d8ce8d9a01a195f3f69d63058f', 8188),
    'services/topology_write.py': ('bc210d1cd22aa0578289b276ecd517b2130a4401a7fd8e180477b8c983c7c194', 11596),
    'static/css/topology.css': ('5c40def2369caeca962a79f8963db385275a46241a4353471fdf52e5486906bd', 4169),
    'static/js/topology.js': ('dfa2f9e140dd9d64f911b80ed78934003b82b2651ce59dd9a96108d6f8e94006', 16593),
    'static/vendor/vis-network-10.1.5/LICENSE-APACHE-2.0': ('1509904280a272780fd69c04b858f512cf216f8e3464a0dd98d8f34416feced9', 10171),
    'static/vendor/vis-network-10.1.5/LICENSE-MIT': ('1f65085e54c036645082257618db2c7b787e68c3b02485e214ecd09e0834ee8f', 1084),
    'static/vendor/vis-network-10.1.5/vis-network.min.js': ('b427322ad953d70ab75d1b798ebb8349863502f244e02de3e12a4ab7dfeddf2c', 653713),
    'templates/topology.html': ('368d058e7d8cf1381a931d98cba47d38170735afe75bb4b508af36574bd39fd5', 4635),
    'templates/users.html': ('beaac76e5b43dc8dda620b895d9e0f030a62640a38b98b682482ab6e041910b8', 6404),
}



V11_NAME = 'topology-v11'
V11_COMMIT = 'ae239799baa6ceb12f4729ec794738ece2939273'
V11_ARTIFACT = '16f0fb427395d343d0dc1ef1d47a6cb6801a2be7e41cc5db697949ff24e1028a'
V11_FILES = (
    'services/topology.py',
    'static/css/topology.css',
    'static/js/topology.js',
    'templates/topology.html',
)
SIDEBAR_BASELINE = {
    'blueprints/monitoring_settings.py': ('72e1a7a96278da01a2e038ec1668ca2d511d7e897cfdef40f14d9d3d70353ba8', 19326),
    'services/navigation_visibility.py': ('9282e6b17336fc0dbd9fdaeeb921439f8f17fa69454a1f4f4a68cc2026976534', 1542),
    'static/css/base.css': ('f62e1800d7131d39766ae73f1c209f778e8f67a3e7352ae70085161d5afc832e', 28192),
    'static/css/monitoring_settings.css': ('648fd4dddff6f067c98809a001559d9f0fdb3afa793801b2eea927e5c1d96a07', 21948),
    'static/js/app.js': ('7b8522e5db15e116a56324659278559482597a5669ec034ad9f2f1965b0ec6ab', 10808),
    'static/js/monitoring_settings.js': ('ebc6dc4840c2261c07704cc6b180f80560d7fdec231689e88cbc6f0d7ed2ab22', 3331),
    'templates/base.html': ('5352d37d19e35d7f0327c286045880f18193e1874a4a021d509679b2c32fe6c0', 14139),
    'templates/monitoring_settings.html': ('e2c082d80cc49bbb6964375235f381ad3695adeb0a8adb44d16d891115bf1003', 29026),
}


V11_BASELINE = {
    'services/topology.py': ('6b55c41b6f6ea08b560642a6cff5f22438c34254e2b9b008e6fc62bc05358f80', 8811),
    'static/css/topology.css': ('914d7d8d24fa79acc891bc9fb92590e639bac0d12a4d7fead9ccf10735626cc3', 4871),
    'static/js/topology.js': ('0026c3b9c9624280e7073262d7f8f863c5ddb73b0db797bac57f92b4cd406990', 27847),
    'templates/topology.html': ('53d245b9ca655be11389cf9ed47dfdc23e0f87a26d8e783a6e963dc27d4e30f2', 5343),
}

ADAPTIVE_NAME = 'topology-adaptive-layout'
ADAPTIVE_COMMIT = 'a493460dca8753f5223fa4903da05383c510f0fe'
ADAPTIVE_ARTIFACT = '97617060d5414e98c624d2133b8a90c55e3aa09ad958c68d295aee743728aa17'
ADAPTIVE_FILES = (
    'static/css/topology.css',
    'static/js/topology.js',
    'templates/topology.html',
)


S3_SCHEMA = 8
S3_NAME = 'integrated-scalability'
S3_COMMIT = '6f48bf25ecf3aa1f2476eb87a4369ef9e95297f5'
S3_ARTIFACT = '191a26225888b42126e04f144f61657a901a1ac43dd15491d6792746de45f42f'
S3_BEFORE = {
    'blueprints/dashboard.py': ('47eb69e73a327e357776f7b487340dcd7beb4b6919e1e4f8a1b915ff3ef70d5d', 3294),
    'blueprints/monitoring.py': ('04fde1ab48c5d9e4af9eab0b58d01f298a797b7613e141dfcc8e8c3c6f134753', 22138),
    'services/monitoring_db.py': None,
    'services/nagios_poller.py': ('0107819df64cc44ab6a10249e8604549dc5c3b114582c54391d9ce4bd857a512', 18281),
    'services/poller_db.py': ('0883468d99de71747563ff924b2e5cd55987bc8fe47bc34daf2b40d49bebe164', 15807),
    'services/stage_db.py': ('c6685fdc9bd96a9af7eb6fe4aac1e28dd4b7c16b504ba7cc44c0681774d00c02', 11503),
    'services/stage_history.py': ('f888d25453414205f184a6c817d229583193cabe0b7b438369f76e0ac480b6e6', 6605),
    'services/stage_service.py': ('cdc6d52c8b37dab0fa12304efbabf70a4f6c24e17e8d57fd0729fc17cd6f7d6a', 3055),
    'static/css/monitoring.css': ('29b26b56d006e18ed87b76ad5f1a20fe2ee9884847cf67174a4555ee13d38687', 22345),
    'templates/monitoring.html': ('935239b292ce818cd5a37249ec823c1e5a450c15287f3581a7e1d717db995483', 49764),
}
ADAPTIVE_PAYLOAD = {
    'static/css/topology.css': ('54d908820cb9f1b6646dcfbd30652a675325c84985ee73664bebc006ec1a15d9', 5063),
    'static/js/topology.js': ('1b415fc280deaebf4fc9e529af4bfdb7eb856235b11a236782b2bc0be0556db9', 33760),
    'templates/topology.html': ('8ea5ba2bc5809ab0c79e297ca277a28a6e0bb806d9ec0dc13c6f0e1d70e6a227', 5715),
}
S3_UNITS = {
    'dashboard-nagios': 'ec1fd2c1b56562f61e1ec7cd2a9e08f97fda1c5c1469535db96581d82b44b3af',
    'nagios-poller': '27f9b9e836ddc97caad5e78cceb79a1faf19860e8d04e286b33ed9212a4113ee',
}


S5_SCHEMA = 9
S5_NAME = 'lightweight-observability'
S5_COMMIT = '967346f1a486754b5f6ebe82a285de873c72cd6e'
S5_ARTIFACT = '06a465376e42a36f6ed5b4e655fd17dddd51d76825e95a4d7dc26bb60bd5b1e8'
S5_BEFORE = {
    'app.py': ('aa911a2ad72690c3bbc8e2d5f5d9553918ef36458a876d7bc74256907a4fd779', 3410),
    'services/nagios_poller.py': ('7d48b4a20401f45fd8834e738ef9875c31aee633776f0bfd9853555d1b7ad2c9', 16676),
    'services/observability.py': None,
    'services/operational_health.py': None,
}
S3_PAYLOAD = {
    'blueprints/dashboard.py': ('f641886bd015a5403f9fa0073cb745213936d1267700cfc708ca3a9e23dbf094', 3240),
    'blueprints/monitoring.py': ('29ce2dc9ab6f312041a86ab2a1f9009fb5ca6138ee47e1255f8cc6e9edcfbc52', 27845),
    'services/monitoring_db.py': ('d16c503b8be4e60f4ab9cf359930e280b379fc0f77b0b992f4e8b031fd83e67c', 10044),
    'services/nagios_poller.py': ('7d48b4a20401f45fd8834e738ef9875c31aee633776f0bfd9853555d1b7ad2c9', 16676),
    'services/poller_db.py': ('17f55f04aeec99097e2ff55fbd0e7d86b4bfaec5e40b8f7fba7df07231c6f29a', 20064),
    'services/stage_db.py': ('3ca69ef73ecae461148153668b5a018100229fc73debe0e67660ed90fd0d85ed', 16189),
    'services/stage_history.py': ('30cb8b5fd919ea466aba276ed2067aaf8b510ee17c06e23348735bb9965624e4', 6950),
    'services/stage_service.py': ('ab33073d6c88d9de90451764b6ec1c35cad1a45bc9beaf6c8954b4d74c8e8d83', 3125),
    'static/css/monitoring.css': ('ced4cc253d5965636a07660389e08f35f40f2ccd104dff47c1043e7355f8b6b8', 23322),
    'templates/monitoring.html': ('f14d578f323d56fd149bd46af2d6051eedeed1f159d5a7a88cc8110d0dba0d7a', 55038),
}


S5_PAYLOAD = {'app.py': ('c36285e1636ce130096db35eb369532604fb9267bae7ab94de1da7a27d97cd24', 3874),
 'services/nagios_poller.py': ('4d2eb01328b07ea723819de965451649534a8bfa5246fce751fb176aa04b63ff', 18801),
 'services/observability.py': ('7ece8150af88ca1b8ad2eb073a28b56c7514f205d9263cf3896c3a25a8fa3206', 10115),
 'services/operational_health.py': ('a5fdd374cc5b96b9256346198bb5d7457b9e82190c720940290ebbe6f9f212a2', 6701)}

HISTORY_SCHEMA = 11
HISTORY_NAME = 'stage-history-reporting'
HISTORY_COMMIT = '7d05e0f5ccb17ea5c77a6d2a60ffb1428c950a60'
HISTORY_ARTIFACT = '57fde4efe6a9d2f37af4f3c3a237f59f1d0b9f229b296fd760985c4b9efd2f18'
HISTORY_DECODER = '3.13.0'
HISTORY_BEFORE = {'blueprints/auth.py': ('348d2919bc0ffe1777897803eb541a108bfd83146f2f88e08208579d05006891', 11694),
 'requirements.txt': ('d4b700645905dd336459799afbbc5cc76b6cde5e69f8f1ab76bc1905cc6e49e2', 183),
 'services/stage_history_report.py': None,
 'static/css/stage_history.css': ('8cda95f665fe7c5b3da27eaca8cc59e71c16bb46aceada28ece21e2ba464bea7', 4335),
 'templates/stage_history.html': ('e91e1ee817d1a5bc7899a30c3867236a728920ce7d378e97f3755acd32dc7542', 3910)}


def file_mode(name):
    return 0o755 if name == 'services/nagios_poller.py' else 0o644


def approval_files(approval):
    if approval['schema'] == HISTORY_SCHEMA:
        return tuple(HISTORY_BEFORE)
    if approval['schema'] == S5_SCHEMA:
        return tuple(S5_BEFORE)
    if approval['schema'] == S3_SCHEMA:
        return tuple(S3_BEFORE)
    if approval['schema'] == 6:
        return ADAPTIVE_FILES
    if approval['schema'] == 5:
        return V11_FILES
    if approval['schema'] == 4:
        return tuple(SIDEBAR_BEFORE)
    if approval['schema'] == 2:
        return TOPOLOGY_FILES
    return COHORT


def file_limit(name):
    return 768 * 1024 if name == TOPOLOGY_VENDOR else MAX_FILE


def build_files(cohort, commit):
    if cohort == HISTORY_NAME and commit == HISTORY_COMMIT:
        return tuple(HISTORY_BEFORE)
    if cohort == S5_NAME and commit == S5_COMMIT:
        return tuple(S5_BEFORE)
    if cohort == S3_NAME and commit == S3_COMMIT:
        return tuple(S3_BEFORE)
    if cohort == 'pr2-runtime':
        return COHORT
    if cohort == TOPOLOGY_NAME and commit == TOPOLOGY_COMMIT:
        return TOPOLOGY_FILES
    if cohort == SIDEBAR_NAME and commit == SIDEBAR_COMMIT:
        return tuple(SIDEBAR_BEFORE)
    if cohort == ADAPTIVE_NAME and commit == ADAPTIVE_COMMIT:
        return ADAPTIVE_FILES
    raise ReleaseError('unsupported cohort or immutable commit')
