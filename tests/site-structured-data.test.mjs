import assert from "node:assert/strict";
import test from "node:test";

import { SITE_JSON_LD, SITE_TITLE } from "../lib/site.ts";

test("homepage structured data links the website to the main site's Person entity", () => {
  const personId = "https://www.zhemin.ltd/#person";
  assert.deepEqual(SITE_JSON_LD, {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "WebSite",
        url: "https://metals.zhemin.ltd/",
        name: SITE_TITLE,
        publisher: { "@id": personId },
        creator: { "@id": personId },
      },
      {
        "@type": "Person",
        "@id": personId,
        name: "Zhemin Lin",
        alternateName: "Zhemin",
        url: "https://www.zhemin.ltd/",
        sameAs: [
          "https://x.com/zheminlin",
          "https://github.com/zheminlin266",
          "https://www.linkedin.com/in/zhemin-lin-47b721169",
          "https://www.xiaohongshu.com/user/profile/5c15276d0000000006036713",
        ],
      },
    ],
  });
});
