# Copyright (c) 2026 Splunk Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import pytest
from pydantic import ValidationError

from src.app import Asset


@pytest.mark.parametrize("field", ["first_run_max_emails", "max_containers"])
@pytest.mark.parametrize("value", [0, -1, -50])
def test_asset_rejects_non_positive_email_limits(field, value):
    with pytest.raises(ValidationError, match="positive integer"):
        Asset(login_email="user@example.com", key_json="{}", **{field: value})


@pytest.mark.parametrize("field", ["first_run_max_emails", "max_containers"])
def test_asset_accepts_positive_email_limits(field):
    asset = Asset(login_email="user@example.com", key_json="{}", **{field: 1})

    assert getattr(asset, field) == 1
