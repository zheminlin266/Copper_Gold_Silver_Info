export const SITE_URL = "https://metals.zhemin.ltd";
export const SITE_TITLE = "铜金供给信息跟踪";

const personId = "https://www.zhemin.ltd/#person";

export const SITE_JSON_LD = {
  "@context": "https://schema.org",
  "@graph": [
    {
      "@type": "WebSite",
      url: `${SITE_URL}/`,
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
};
