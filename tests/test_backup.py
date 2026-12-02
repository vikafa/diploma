import json
import pytest
from scripts.backup import checked_manifest,digest


def test_backup_rejects_modified_files(tmp_path):
    dump=tmp_path/'database.dump';dump.write_bytes(b'original')
    (tmp_path/'manifest.json').write_text(json.dumps({'format':1,'files':{'database.dump':digest(dump)}}))
    assert checked_manifest(tmp_path)['format']==1
    dump.write_bytes(b'changed')
    with pytest.raises(RuntimeError,match='целостность'):checked_manifest(tmp_path)


def test_backup_rejects_paths_outside_backup(tmp_path):
    outside=tmp_path/'outside';outside.write_bytes(b'private')
    folder=tmp_path/'backup';folder.mkdir()
    dump=folder/'database.dump';dump.write_bytes(b'dump')
    (folder/'manifest.json').write_text(json.dumps({'format':1,'files':{'database.dump':digest(dump),'../outside':digest(outside)}}))
    with pytest.raises(RuntimeError,match='целостность'):checked_manifest(folder)
