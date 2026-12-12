def result_ids(response):
    assert response.status_code == 200, response.content
    return [row["id"] for row in response.json()["results"]]
