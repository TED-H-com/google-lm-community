alter table joplin_catalog modify (item_id varchar2(36));
-- statement
alter table joplin_links modify (item_id varchar2(36));
-- statement
update joplin_links l set item_id='ocr:' ||
 (select json_value(c.item_data, '$.props.ocr_resource_id')
  from joplin_catalog c where c.item_id=l.item_id and c.origin='ocr')
where exists (select 1 from joplin_catalog c where c.item_id=l.item_id and c.origin='ocr');
-- statement
update joplin_catalog c set
 item_id='ocr:' || json_value(c.item_data, '$.props.ocr_resource_id'),
 dirty=1
where c.origin='ocr';
