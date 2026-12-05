-- 0074：公司取材先打分、再取页（#21 第 ③ 步）。
--
-- 公司取材原先按建立时刻取一页对象，再在应用里按问题排序：相关对象不在第一页就永远排不到。改成在 scope 里全部可读对象
-- 上用 pg_trgm 的 word_similarity(问题, 对象文字) 打分，再截断取页（world_v03_list.ranked_objects）。
--
--   * pg_trgm：受信任扩展，库属主（迁移身份，不是超级用户）自己能装，外接库不用另找数据库负责人。
--   * gov_world_search_text(payload, block_ids)：一个修订载荷里参与检索的文字，即标题、块文字与块内组件的 text。
--     block_ids 为 NULL 取全部块，否则只取这些块：只读得到 formal 的调用者只按正式块打分，排序本身不漏出他看不到的文字。
--     IMMUTABLE：#23（别名与候选查找）要在它上面建三元组表达式索引做 KNN。
--
-- 这一步不建三元组索引：RLS 下 word_similarity 等不是 leakproof，作过滤条件用不上三元组索引；先打分后截断本来就要给
-- 每个可读对象算分。

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE FUNCTION gov_world_search_text(payload jsonb, block_ids text[] DEFAULT NULL) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE SET search_path=pg_catalog AS $$
    SELECT concat_ws(E'\n', payload->>'title', (
        SELECT string_agg(concat_ws(E'\n', block.value->>'text', (
                   SELECT string_agg(component.value->>'text', E'\n')
                     FROM jsonb_array_elements(CASE WHEN jsonb_typeof(block.value->'components') = 'array'
                                                    THEN block.value->'components' END) AS component(value))),
               E'\n' ORDER BY block.key)
          FROM jsonb_each(CASE WHEN jsonb_typeof(payload->'blocks') = 'object' THEN payload->'blocks' END) AS block
         WHERE jsonb_typeof(block.value) = 'object' AND (block_ids IS NULL OR block.key = ANY(block_ids))))
$$;
