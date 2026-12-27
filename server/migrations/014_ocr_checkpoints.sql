create table source_ocr_pages (
 source_id varchar2(26) not null references sources(id) on delete cascade,
 cache_key char(64) not null,
 page_number number(10) not null,
 text_content clob,
 created_at timestamp with time zone default systimestamp not null,
 primary key(source_id,cache_key,page_number)
);
