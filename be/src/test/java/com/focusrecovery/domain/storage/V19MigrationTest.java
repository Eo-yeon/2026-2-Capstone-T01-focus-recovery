package com.focusrecovery.domain.storage;

import static org.assertj.core.api.Assertions.*;
import java.util.*;
import org.flywaydb.core.Flyway;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.SingleConnectionDataSource;

class V19MigrationTest {
 @Test void keepsComposeRowsWithOriginalCeilingAndAddsAppendOnlyRecoveryHistory() {
  verify("jdbc:h2:mem:compose131_"+UUID.randomUUID()+";MODE=MySQL;DATABASE_TO_LOWER=TRUE;DB_CLOSE_DELAY=-1","sa","");
 }
 @Test @org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable(named="FOCUS101_MYSQL_URL",matches="jdbc:mysql://127\\.0\\.0\\.1:3311[123]/focus101.*")
 void actualMysqlV18ToV19PreservesComposeRows(){
  String base=System.getenv("FOCUS101_MYSQL_URL"),password=System.getenv("FOCUS101_MYSQL_PASSWORD"),schema="focus101_compose131_"+UUID.randomUUID().toString().replace("-","");
  var ds=new SingleConnectionDataSource(base,"root",password,true);new JdbcTemplate(ds).execute("CREATE DATABASE "+schema+" CHARACTER SET utf8mb4");ds.destroy();
  verify(base.replaceFirst("/focus101[^?]*","/"+schema),"root",password);
 }
 void verify(String url,String user,String password){
  new V17MigrationTest().verify(url,user,password);
  var ds=new SingleConnectionDataSource(url,user,password,true);var jdbc=new JdbcTemplate(ds);
  Flyway.configure().dataSource(ds).target("18").load().migrate();
  var before=new V2MigrationTest().normalize(jdbc.queryForList("SELECT * FROM compose_request"));
  assertThat(before).isNotEmpty();
  var flyway=Flyway.configure().dataSource(ds).load();assertThat(flyway.migrate().migrationsExecuted).isEqualTo(1);
  assertThat(new V2MigrationTest().normalize(jdbc.queryForList("SELECT "+String.join(",",before.getFirst().keySet())+" FROM compose_request"))).containsExactlyInAnyOrderElementsOf(before);
  assertThat(jdbc.queryForList("SELECT DISTINCT attempt_limit FROM compose_request",Integer.class)).containsExactly(3);
  assertThat(jdbc.queryForObject("SELECT COUNT(*) FROM compose_recovery",Integer.class)).isZero();
  String request=jdbc.queryForObject("SELECT compose_request_id FROM compose_request LIMIT 1",String.class);
  String insert="INSERT INTO compose_recovery VALUES(?,?,'AI_NOT_READY',3,NULL,CURRENT_TIMESTAMP,?,'synthetic-ticket-131')";
  jdbc.update(insert,request,1,UUID.randomUUID().toString());
  assertThatThrownBy(()->jdbc.update(insert,request,1,UUID.randomUUID().toString())).isInstanceOf(org.springframework.dao.DataIntegrityViolationException.class);
  // MySQL reports CHECK violations (3819) as uncategorized, H2 as integrity violations.
  assertThatThrownBy(()->jdbc.update(insert,request,4,UUID.randomUUID().toString())).isInstanceOf(org.springframework.dao.DataAccessException.class);
  assertThat(jdbc.queryForObject("SELECT COUNT(*) FROM compose_recovery",Integer.class)).isEqualTo(1);
  assertThatThrownBy(()->jdbc.update(insert,UUID.randomUUID().toString(),1,UUID.randomUUID().toString())).isInstanceOf(org.springframework.dao.DataIntegrityViolationException.class);
  assertThat(flyway.migrate().migrationsExecuted).isZero();flyway.validate();ds.destroy();
 }
}
